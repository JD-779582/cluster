#!/usr/bin/env python3
"""Central controller prototype for a multi-node NexoRadar deployment."""
import hashlib
import hmac
import html
import json
import logging
import math
import ipaddress
import os
import re
import secrets
import shlex
import threading
import tempfile
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, as_completed
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit
import psycopg
from card_codes import (
    decrypt as decrypt_card_code,
    digest as card_digest,
    encrypt as encrypt_card_code,
    generate as generate_card_code,
    prefix as card_prefix,
)
from payment_gateway import (
    DEFAULT_SETTINGS as DEFAULT_PAYMENT_SETTINGS,
    PaymentGatewayRejected,
    PaymentRequestTimedOut,
    absolute_callback_urls,
    calculate_payment_total,
    callback_parameters,
    create_payment,
    load_settings as load_payment_settings,
    public_settings as public_payment_settings,
    qr_svg_data,
    save_settings as save_payment_settings,
    validate_settings as validate_payment_settings,
    verify_callback as verify_epay_callback,
)
from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import Type
from console_ui import LICENSE_STATUS, AccessResult, admin_page, customer_page, payment_order_page, payment_shop_page
from scheduling import available_nodes, select_node

DATABASE_URL = os.environ.get("DATABASE_URL")
ADMIN_PASSWORD_HASH = os.environ.get("ADMIN_PASSWORD_HASH", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
ADMIN_PASSWORD_FILE = os.environ.get("ADMIN_PASSWORD_FILE", "/data/admin-password.hash")
ADMIN_LOGIN_PATH_FILE = os.environ.get("ADMIN_LOGIN_PATH_FILE", "/data/admin-login-path")
ADMIN_LOGIN_PATH_PENDING_FILE = os.environ.get("ADMIN_LOGIN_PATH_PENDING_FILE", "/data/admin-login-path.pending")
PASSWORD_HASHER = PasswordHasher()
admin_password_lock = threading.Lock()
if ADMIN_PASSWORD_HASH:
    if extract_parameters(ADMIN_PASSWORD_HASH).type is not Type.ID:
        raise ValueError("ADMIN_PASSWORD_HASH must be an Argon2id hash")
elif not ADMIN_PASSWORD:
    raise ValueError("Set ADMIN_PASSWORD_HASH to an Argon2id hash or configure ADMIN_PASSWORD")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8080").rstrip("/")


def session_cookie_secure(public_url):
    return "; Secure" if urlsplit(public_url).scheme == "https" else ""


COOKIE_SECURE = session_cookie_secure(PUBLIC_URL)
PORT = int(os.environ.get("CONTROLLER_PORT", "8080"))
HEARTBEAT_MAX_AGE = int(os.environ.get("HEARTBEAT_MAX_AGE", "120"))
EXPIRED_CONTAINER_RETENTION = timedelta(days=5)
TRAFFIC_SAMPLE_INTERVAL_SECONDS = max(
    15, min(300, int(os.environ.get("TRAFFIC_SAMPLE_INTERVAL_SECONDS", "30"))),
)
ADMIN_ROUTE_SUFFIXES = {
    "overview": "",
    "nodes": "/nodes",
    "enroll": "/enroll",
    "cards": "/cards",
    "licenses": "/licenses",
    "renewal-cards": "/renewal-cards",
    "migrations": "/migrations",
    "renewal": "/renew",
    "security": "/security",
    "payments": "/payments",
    "payment-orders": "/payment-orders",
}


def admin_route_views(login_path=None):
    base_path = (login_path or ADMIN_LOGIN_PATH).rstrip("/")
    return {
        base_path + suffix: view
        for view, suffix in ADMIN_ROUTE_SUFFIXES.items()
    }


def validate_admin_login_path(path):
    if path == "/admin":
        return path
    if not isinstance(path, str) or not re.fullmatch(r"/[A-Za-z0-9_-]{5,64}", path):
        raise ValueError("登录路径须以 / 开头，后接 5–64 位英文字母、数字、连字符或下划线")
    if path in admin_route_views("/admin") or path.startswith("/admin/"):
        raise ValueError("登录路径与后台管理路由冲突")
    return path


def load_admin_login_path():
    try:
        with open(ADMIN_LOGIN_PATH_FILE, encoding="utf-8") as path_file:
            saved_path = path_file.read().strip()
    except FileNotFoundError:
        return "/admin"
    return validate_admin_login_path(saved_path)


def load_pending_admin_login_path():
    try:
        with open(ADMIN_LOGIN_PATH_PENDING_FILE, encoding="utf-8") as path_file:
            pending_path = path_file.read().strip()
    except FileNotFoundError:
        return ""
    return validate_admin_login_path(pending_path)


def write_admin_login_path_file(path, destination):
    validated_path = validate_admin_login_path(path)
    directory = os.path.dirname(os.path.abspath(destination))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".admin-login-path-", dir=directory)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as path_file:
            path_file.write(validated_path + "\n")
            path_file.flush()
            os.fsync(path_file.fileno())
        os.replace(temporary_path, destination)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise
    return validated_path


def save_admin_login_path(path):
    return write_admin_login_path_file(path, ADMIN_LOGIN_PATH_FILE)


def save_pending_admin_login_path(path):
    validated_path = validate_admin_login_path(path)
    if validated_path == ADMIN_LOGIN_PATH:
        try:
            os.unlink(ADMIN_LOGIN_PATH_PENDING_FILE)
        except FileNotFoundError:
            pass
        return ""
    return write_admin_login_path_file(validated_path, ADMIN_LOGIN_PATH_PENDING_FILE)


admin_login_path_lock = threading.Lock()
ADMIN_LOGIN_PATH = load_admin_login_path()
ADMIN_PENDING_LOGIN_PATH = load_pending_admin_login_path()
if ADMIN_PENDING_LOGIN_PATH == ADMIN_LOGIN_PATH:
    try:
        os.unlink(ADMIN_LOGIN_PATH_PENDING_FILE)
    except FileNotFoundError:
        pass
    except OSError:
        logging.exception("Could not remove redundant pending administrator login path")
    ADMIN_PENDING_LOGIN_PATH = ""


def activate_pending_admin_login_path():
    global ADMIN_LOGIN_PATH, ADMIN_PENDING_LOGIN_PATH
    with admin_login_path_lock:
        pending_path = load_pending_admin_login_path()
        if not pending_path:
            ADMIN_PENDING_LOGIN_PATH = ""
            return ADMIN_LOGIN_PATH
        ADMIN_LOGIN_PATH = save_admin_login_path(pending_path)
        ADMIN_PENDING_LOGIN_PATH = ""
        try:
            os.unlink(ADMIN_LOGIN_PATH_PENDING_FILE)
        except FileNotFoundError:
            pass
        except OSError:
            logging.exception("Could not remove activated pending administrator login path")
        return ADMIN_LOGIN_PATH


TRUSTED_PROXY_NETWORKS = [ipaddress.ip_network(value.strip(), strict=False) for value in os.environ.get("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128").split(",") if value.strip()]
PRIVATE_NODE_API_NETWORKS = [ipaddress.ip_network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16", "fc00::/7", "fe80::/10", "::1/128")]


def connect_database():
    if DATABASE_URL:
        return psycopg.connect(DATABASE_URL, autocommit=True)
    return psycopg.connect(
        host=os.environ.get("PGHOST", "postgres"),
        port=int(os.environ.get("PGPORT", "5432")),
        dbname=os.environ.get("PGDATABASE", "nexoradar"),
        user=os.environ.get("PGUSER", "nexoradar"),
        password=os.environ["PGPASSWORD"],
        autocommit=True,
    )


db = connect_database()
legacy_license_table = db.execute(
    "select 1 from information_schema.columns where table_schema=current_schema() and table_name='licenses' and column_name='code'"
).fetchone()
if legacy_license_table:
    raise RuntimeError("Legacy plaintext card database detected. Back it up and run migrate_plaintext_cards.py before starting this controller.")
with db.cursor() as cursor:
    cursor.execute("""
create table if not exists nodes (
  id text primary key, name text not null, api_url text not null,
  token_hash text not null, public_ip text not null, public_host text not null default '', enabled integer not null default 1,
  capacity integer not null default 100, bandwidth_mbps integer not null default 100, priority integer not null default 1, port_min integer not null default 9000,
  port_max integer not null default 25000, last_seen text, active_instances integer not null default 0,
  client_cidrs jsonb not null default '[]'::jsonb, api_ok boolean not null default false,
  state text not null default 'online', cpu_usage numeric not null default 0, memory_usage numeric not null default 0, disk_usage numeric not null default 0,
  api_checked_at text, created_at text not null
)
""")
    cursor.execute("alter table nodes add column if not exists active_instances integer not null default 0")
    cursor.execute("alter table nodes add column if not exists bandwidth_mbps integer not null default 100")
    cursor.execute("alter table nodes add column if not exists priority integer not null default 1")
    cursor.execute("alter table nodes add column if not exists public_host text not null default ''")
    cursor.execute("alter table nodes add column if not exists client_cidrs jsonb not null default '[]'::jsonb")
    cursor.execute("alter table nodes add column if not exists api_ok boolean not null default false")
    cursor.execute("alter table nodes add column if not exists api_checked_at text")
    cursor.execute("alter table nodes add column if not exists state text not null default 'online'")
    cursor.execute("alter table nodes add column if not exists cpu_usage numeric not null default 0")
    cursor.execute("alter table nodes add column if not exists memory_usage numeric not null default 0")
    cursor.execute("alter table nodes add column if not exists disk_usage numeric not null default 0")
    cursor.execute("""
create table if not exists licenses (
  id text primary key, code_hash text not null unique, code_prefix text not null, code_encrypted text,
  days integer not null, kind text not null default 'activation', status text not null default 'new',
  created_at text not null
)
""")
    cursor.execute("alter table licenses add column if not exists kind text not null default 'activation'")
    cursor.execute("alter table licenses add column if not exists code_encrypted text")
    cursor.execute("""
create table if not exists instances (
  id text primary key, license_id text not null unique, node_id text not null,
  container_id text, port integer, public_host text not null default '', address text, status text not null,
  expires_at text, cleanup_after timestamptz, container_cleaned_at timestamptz,
  traffic_rx bigint not null default 0, traffic_tx bigint not null default 0, created_at text not null,
  foreign key(license_id) references licenses(id), foreign key(node_id) references nodes(id)
)
""")
    cursor.execute("create index if not exists instances_active_expiry_idx on instances(expires_at) where status='active'")
    cursor.execute("create index if not exists instances_paused_expiry_idx on instances(expires_at) where status='paused'")
    cursor.execute("create index if not exists instances_node_status_idx on instances(node_id,status)")
    cursor.execute("alter table instances add column if not exists public_host text not null default ''")
    cursor.execute("alter table instances add column if not exists container_name text")
    cursor.execute("alter table instances add column if not exists cleanup_after timestamptz")
    cursor.execute("alter table instances add column if not exists container_cleaned_at timestamptz")
    cursor.execute("""update instances set cleanup_after=expires_at::timestamptz + interval '5 days'
        where status='expired' and cleanup_after is null and expires_at ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'""")
    cursor.execute("create index if not exists instances_expired_cleanup_idx on instances(cleanup_after) where status='expired' and container_cleaned_at is null")
    cursor.execute("alter table instances add column if not exists traffic_rx bigint not null default 0")
    cursor.execute("alter table instances add column if not exists traffic_tx bigint not null default 0")
    cursor.execute("alter table instances add column if not exists traffic_sampled_at timestamptz")
    cursor.execute("alter table instances add column if not exists traffic_upload_rate double precision")
    cursor.execute("alter table instances add column if not exists traffic_download_rate double precision")
    cursor.execute("alter table instances add column if not exists create_attempts integer not null default 0")
    cursor.execute("alter table instances add column if not exists create_retry_at timestamptz not null default now()")
    cursor.execute("create index if not exists instances_create_retry_idx on instances(create_retry_at) where status='creating'")
    cursor.execute("""
create table if not exists enrollment_tokens (
  token_hash text primary key, node_id text not null, name text not null,
  public_ip text not null, api_url text not null default '', capacity integer not null,
  bandwidth_mbps integer not null default 100, port_min integer not null,
  port_max integer not null, client_cidrs jsonb not null default '[]'::jsonb,
  expires_at timestamptz not null, used_at timestamptz
)
""")
    cursor.execute("alter table enrollment_tokens add column if not exists client_cidrs jsonb not null default '[]'::jsonb")
    cursor.execute("alter table enrollment_tokens add column if not exists api_url text not null default ''")
    cursor.execute("alter table enrollment_tokens add column if not exists bandwidth_mbps integer not null default 100")
    cursor.execute("""create table if not exists jobs (id text primary key, job_type text not null, idempotency_key text not null unique, license_id text, instance_id text, node_id text, status text not null, attempts integer not null default 0, error_message text, created_at text not null, finished_at text)""")
    cursor.execute("alter table jobs add column if not exists source_node_id text")
    cursor.execute("alter table jobs add column if not exists source_container_id text")
    cursor.execute("alter table jobs add column if not exists source_port integer")
    cursor.execute("alter table jobs add column if not exists target_port integer")
    cursor.execute("alter table jobs add column if not exists result_message text")
    cursor.execute("alter table jobs add column if not exists phase text not null default 'prepare'")
    cursor.execute("alter table jobs add column if not exists next_attempt_at timestamptz not null default now()")
    cursor.execute("""update jobs set status='interrupted', error_message='源容器身份缺失，无法恢复旧版任务'
        where job_type='migrate' and source_node_id is null and status in ('pending','running','failed')""")
    cursor.execute("""create unique index if not exists jobs_one_migration_per_instance_idx on jobs(instance_id)
        where job_type='migrate' and status in ('pending','running','cleanup','needs_attention')""")
    cursor.execute("""create table if not exists audit_logs (id bigserial primary key, actor text not null, action text not null, target_type text, target_id text, payload jsonb not null default '{}'::jsonb, created_at timestamptz not null default now())""")
    cursor.execute("""
create table if not exists payment_orders (
  order_no text primary key, provider text not null default 'epay', kind text not null,
  days integer not null, base_amount numeric(12,2) not null default 0, fee_amount numeric(12,2) not null default 0,
  amount numeric(12,2) not null, currency text not null default 'CNY',
  method text not null, status text not null default 'pending', provider_trade_no text unique,
  payment_url text not null default '', payment_qr_payload text not null default '', fulfilled_license_id text references licenses(id),
  target_license_id text references licenses(id), failure_reason text not null default '', created_at timestamptz not null, paid_at timestamptz
)
""")
    cursor.execute("alter table payment_orders add column if not exists target_license_id text references licenses(id)")
    cursor.execute("alter table payment_orders add column if not exists base_amount numeric(12,2) not null default 0")
    cursor.execute("alter table payment_orders add column if not exists fee_amount numeric(12,2) not null default 0")
    cursor.execute("alter table payment_orders add column if not exists payment_qr_payload text not null default ''")
    cursor.execute("create index if not exists payment_orders_created_idx on payment_orders(created_at desc)")
    cursor.execute("create index if not exists payment_orders_status_idx on payment_orders(status,created_at)")
db_lock = threading.Lock()


def reconnect_database():
    global db
    with db_lock:
        try:
            db.close()
        except Exception:
            logging.exception("Could not close the stale PostgreSQL connection")
        db = connect_database()


sessions = {}
session_lock = threading.Lock()
LOGIN_WINDOW = 300
LOGIN_ATTEMPTS = 5
login_attempts = {}
login_lock = threading.Lock()
login_slots = threading.BoundedSemaphore(4)
REDEEM_RESULTS = {}
ADMIN_NOTICES = {}
PAYMENT_SETTINGS_PATH = os.environ.get("PAYMENT_SETTINGS_FILE", "/data/payment-settings.json")
PAYMENT_TEST_MODE = os.environ.get("PAYMENT_TEST_MODE", "0").strip() == "1"
payment_settings_lock = threading.RLock()
try:
    PAYMENT_SETTINGS = load_payment_settings(PAYMENT_SETTINGS_PATH)
except (OSError, ValueError, json.JSONDecodeError):
    logging.exception("Could not load payment settings")
    PAYMENT_SETTINGS = dict(DEFAULT_PAYMENT_SETTINGS)
SECRETS_PATH = os.environ.get("NODE_SECRETS_FILE", "/data/node-secrets.json")
os.makedirs(os.path.dirname(SECRETS_PATH), exist_ok=True)
try:
    with open(SECRETS_PATH, encoding="utf-8") as secret_file:
        NODE_SECRETS = json.load(secret_file)
except FileNotFoundError:
    NODE_SECRETS = {}


def save_node_secrets():
    temporary = SECRETS_PATH + ".tmp"
    with open(temporary, "w", encoding="utf-8") as secret_file:
        json.dump(NODE_SECRETS, secret_file)
    os.chmod(temporary, 0o600)
    os.replace(temporary, SECRETS_PATH)


def create_instance_renewal_payment_order(order_no, provider, target_license_id, instance_id, days, base_amount, fee_amount, amount, method, created_at):
    with db_lock, db.transaction():
        target = db.execute(
            """select l.status,i.status,i.container_cleaned_at from licenses l
               join instances i on i.license_id=l.id
               where l.id=%s and i.id=%s and l.kind='activation' and l.status in ('used','expired')
               for update of l,i""",
            (target_license_id, instance_id),
        ).fetchone()
        if not target or target[1] not in ("active", "paused", "expired"):
            raise ValueError("该实例状态已变化，请刷新后重试")
        if target[2] is not None:
            raise ValueError("实例容器已清理，不能在线续期")
        if instance_has_migration(instance_id):
            raise ValueError("该实例正在迁移，请稍后重试")
        db.execute(
            """insert into payment_orders(order_no,provider,kind,days,base_amount,fee_amount,amount,currency,method,status,target_license_id,created_at)
               values(%s,%s,'renewal',%s,%s,%s,%s,'CNY',%s,'pending',%s,%s)""",
            (order_no, provider, days, base_amount, fee_amount, amount, method, target_license_id, created_at),
        )


def fulfill_payment_order(order_no, provider, trade_no, paid_amount=None, paid_method=None):
    with db_lock, db.transaction():
        order = db.execute(
            """select kind,days,amount,method,status,provider_trade_no,target_license_id
               from payment_orders where order_no=%s and provider=%s for update""",
            (order_no, provider),
        ).fetchone()
        if not order:
            raise ValueError("payment order not found")
        kind, days, amount, method, status, stored_trade_no, target_license_id = order
        if paid_amount is not None and Decimal(str(amount)) != paid_amount:
            raise ValueError("payment amount does not match order")
        if paid_method is not None and paid_method != method:
            raise ValueError("payment method does not match order")
        if status == "fulfilled":
            if stored_trade_no == trade_no:
                return "success"
            raise ValueError("payment order has already been fulfilled")
        if status != "pending":
            raise ValueError("payment order is not payable")

        now = now_utc()
        fulfilled_license_id = None
        if target_license_id:
            target = db.execute(
                """select i.id,i.expires_at,i.status,i.node_id,n.api_url,l.status from licenses l
                   join instances i on i.license_id=l.id
                   join nodes n on n.id=i.node_id
                   where l.id=%s and l.kind='activation' and l.status in ('used','expired')
                   and i.status in ('active','paused','expired') and i.container_cleaned_at is null for update of l,i""",
                (target_license_id,),
            ).fetchone()
            if not target:
                raise ValueError("续期实例不存在或已失效")
            instance_id, raw_expiry, instance_status, node_id, node_api_url, license_status = target
            expiry = datetime.fromisoformat(raw_expiry) if raw_expiry else now
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if instance_has_migration(instance_id):
                raise ValueError("实例正在迁移，请完成迁移后重新续期")
            restore_instance = instance_status == "expired" or expiry <= now
            if restore_instance:
                try:
                    node_request({"id": node_id, "api_url": node_api_url}, "POST", f"/v1/instances/{instance_id}/start")
                except NodeRequestError as error:
                    if error.status == 404 and error.error_code == "instance_not_found":
                        raise ValueError("原雷达容器已删除，无法保留原地址续期") from error
                    raise ValueError("原雷达容器恢复失败，续期期限未修改") from error
                except (OSError, RuntimeError) as error:
                    raise ValueError("无法确认雷达容器已恢复，续期期限未修改") from error
            next_expiry = (max(expiry, now) + timedelta(days=int(days))).astimezone(timezone.utc).isoformat(timespec="seconds")
            next_status = "paused" if instance_status == "paused" and not restore_instance else "active"
            db.execute("update instances set expires_at=%s,status=%s,cleanup_after=null,container_cleaned_at=null where id=%s", (next_expiry, next_status, instance_id))
            if license_status == "expired":
                db.execute("update licenses set status='used' where id=%s", (target_license_id,))
            action = "payment_renewal_completed"
            details = {"license_id": target_license_id, "instance_id": instance_id, "days": int(days), "restored": restore_instance}
        else:
            license_id = secrets.token_hex(16)
            raw_code = generate_card_code(kind, int(days))
            created_at = now.isoformat(timespec="seconds")
            db.execute(
                """insert into licenses(id,code_hash,code_prefix,code_encrypted,days,kind,status,created_at)
                   values(%s,%s,%s,%s,%s,%s,'new',%s)""",
                (license_id, card_digest(raw_code), card_prefix(raw_code), encrypt_card_code(raw_code), int(days), kind, created_at),
            )
            fulfilled_license_id = license_id
            action = "payment_card_issued"
            details = {"kind": kind, "days": int(days)}
        db.execute(
            """update payment_orders set status='fulfilled',provider_trade_no=%s,
               fulfilled_license_id=%s,paid_at=%s,failure_reason='' where order_no=%s""",
            (trade_no, fulfilled_license_id, now, order_no),
        )
        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values(%s,%s,%s,%s,%s::jsonb)",
            (provider, action, "payment_order", order_no, json.dumps(details)),
        )
    return "success"


def settle_epay_callback(parameters):
    with payment_settings_lock:
        settings = dict(PAYMENT_SETTINGS)
    if not verify_epay_callback(settings, parameters):
        raise ValueError("invalid payment callback")
    if parameters.get("trade_status", "").strip().upper() not in ("TRADE_SUCCESS", "TRADE_FINISHED"):
        return "success"
    order_no = parameters.get("out_trade_no", "").strip()
    trade_no = parameters.get("trade_no", "").strip()
    if not order_no or not trade_no:
        raise ValueError("payment callback is missing order identifiers")
    try:
        paid_amount = Decimal(parameters.get("money", ""))
    except InvalidOperation as error:
        raise ValueError("payment callback amount is invalid") from error
    if not paid_amount.is_finite() or paid_amount <= 0:
        raise ValueError("payment callback amount is invalid")
    return fulfill_payment_order(
        order_no, "epay", trade_no, paid_amount, parameters.get("type", "").strip().lower(),
    )


def settle_test_payment(order_no):
    if not PAYMENT_TEST_MODE:
        raise ValueError("本地模拟付款未启用")
    return fulfill_payment_order(order_no, "test", "local-test-" + order_no)


def now_utc():
    return datetime.now(timezone.utc)


def verify_admin_password(password):
    with admin_password_lock:
        try:
            with open(ADMIN_PASSWORD_FILE, encoding="utf-8") as password_file:
                configured_hash = password_file.read().strip()
        except FileNotFoundError:
            configured_hash = ADMIN_PASSWORD_HASH
        except OSError:
            logging.exception("Could not read the persisted administrator password hash")
            return False
        if configured_hash:
            try:
                return PASSWORD_HASHER.verify(configured_hash, password)
            except (InvalidHashError, VerificationError):
                return False
        return hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode())


def save_admin_password_hash(password_hash):
    password_directory = os.path.dirname(os.path.abspath(ADMIN_PASSWORD_FILE))
    os.makedirs(password_directory, mode=0o700, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".admin-password-", dir=password_directory)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as password_file:
            password_file.write(password_hash + "\n")
            password_file.flush()
            os.fsync(password_file.fileno())
        with admin_password_lock:
            os.replace(temporary_path, ADMIN_PASSWORD_FILE)
            os.chmod(ADMIN_PASSWORD_FILE, 0o600)
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary_path)
        except FileNotFoundError:
            pass
        raise


def admin_login_status(source, password):
    now = time.monotonic()
    with login_lock:
        for address, (_, expiry) in list(login_attempts.items()):
            if expiry <= now:
                del login_attempts[address]
        count, expiry = login_attempts.get(source, (0, now + LOGIN_WINDOW))
        if count >= LOGIN_ATTEMPTS or not login_slots.acquire(blocking=False):
            return 429
        login_attempts[source] = (count + 1, expiry)
    try:
        if verify_admin_password(password):
            with login_lock:
                login_attempts.pop(source, None)
            return 200
        return 403
    finally:
        login_slots.release()


def valid_node_api_url(value):
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    if (not parsed.hostname or parsed.username is not None or parsed.password is not None
            or port == 0 or parsed.scheme not in ("http", "https")
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        return False
    if parsed.scheme == "https":
        if port == 80:
            return False
        host = parsed.hostname.lower().rstrip(".")
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            pass
        labels = host.split(".")
        return len(labels) >= 2 and all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in labels
        )
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address.version == network.version and address in network for network in PRIVATE_NODE_API_NETWORKS)


class NodeRequestError(RuntimeError):
    def __init__(self, status, detail):
        super().__init__(f"Node returned HTTP {status}: {detail}")
        self.status = status
        self.error_code = None
        try:
            payload = json.loads(detail)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            self.error_code = payload.get("code")


class RejectNodeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, status, message, headers, new_url):
        return None


NODE_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectNodeRedirect())


def node_request(node, method, path, body=None):
    if not valid_node_api_url(node.get("api_url", "")):
        raise RuntimeError("Node API URL is not HTTPS or a private-network HTTP address")
    # The controller stores only token hashes. The raw token is provided at registration,
    # then retained in memory for this prototype so it is never written to the database.
    secret = NODE_SECRETS.get(node["id"])
    if not secret:
        raise RuntimeError("Node credential is unavailable in controller memory")
    payload = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        node["api_url"].rstrip("/") + path,
        data=payload,
        method=method,
        headers={"Authorization": "Bearer " + secret, "Content-Type": "application/json"},
    )
    try:
        with NODE_HTTP.open(request, timeout=15) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise NodeRequestError(error.code, detail) from error


def node_rows():
    with db_lock:
        rows = db.execute("select id,name,api_url,token_hash,public_ip,public_host,enabled,capacity,bandwidth_mbps,priority,port_min,port_max,last_seen,active_instances,client_cidrs,api_ok,api_checked_at,state,cpu_usage,memory_usage,disk_usage from nodes").fetchall()
    return [dict(zip(("id", "name", "api_url", "token_hash", "public_ip", "public_host", "enabled", "capacity", "bandwidth_mbps", "priority", "port_min", "port_max", "last_seen", "active_instances", "client_cidrs", "api_ok", "api_checked_at", "state", "cpu_usage", "memory_usage", "disk_usage"), row)) for row in rows]


def delete_node(node_id):
    if not node_id:
        raise ValueError("缺少节点 ID")
    with db_lock, db.transaction():
        node = db.execute(
            "select name,state from nodes where id=%s for update", (node_id,),
        ).fetchone()
        if not node:
            raise ValueError("节点不存在或已删除")
        name, state = node
        if state == "online":
            raise ValueError("请先将节点调度状态改为排空、维护、下线或禁用")
        instance_count = db.execute(
            "select count(*) from instances where node_id=%s", (node_id,),
        ).fetchone()[0]
        if instance_count:
            raise ValueError(f"节点仍关联 {instance_count} 条卡密/实例记录，请先迁移或处理这些记录")
        pending_jobs = db.execute(
            """select count(*) from jobs where (node_id=%s or source_node_id=%s)
               and status in ('pending','running','cleanup','needs_attention')""",
            (node_id, node_id),
        ).fetchone()[0]
        if pending_jobs:
            raise ValueError(f"节点仍有 {pending_jobs} 个未完成任务，请先处理迁移任务")
        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values('admin','delete_node','node',%s,%s::jsonb)",
            (node_id, json.dumps({"name": name, "state": state})),
        )
        db.execute("delete from enrollment_tokens where node_id=%s", (node_id,))
        deleted = db.execute("delete from nodes where id=%s", (node_id,))
        if deleted.rowcount != 1:
            raise ValueError("节点记录已变化，请刷新后重试")

    previous_secret = NODE_SECRETS.pop(node_id, None)
    if previous_secret is not None:
        try:
            save_node_secrets()
        except OSError:
            NODE_SECRETS[node_id] = previous_secret
            logging.exception("Could not remove credentials for deleted node %s", node_id)
            raise RuntimeError("节点已从面板移除，但节点凭证文件清理失败")
    return name


def node_public_host(node):
    return (node.get("public_host") or node.get("public_ip") or "").strip()


def normalize_license_code(code):
    return code.strip()


def license_digest(code):
    return card_digest(code)


def license_prefix(code):
    normalized = normalize_license_code(code)
    return card_prefix(normalized) if normalized else ""


def find_license(code, kind=None):
    normalized = normalize_license_code(code)
    if not normalized or len(normalized) > 256:
        return None
    query = "select id,days,status from licenses where code_hash=%s"
    parameters = [license_digest(normalized)]
    if kind:
        query += " and kind=%s"
        parameters.append(kind)
    return db.execute(query, parameters).fetchone()


def resource_percentage(value):
    if value is None:
        return None
    percentage = float(value)
    if not math.isfinite(percentage) or not 0 <= percentage <= 100:
        raise ValueError("invalid resource percentage")
    return percentage


def normalize_public_host(value):
    host = value.strip().lower().rstrip(".")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not 1 <= len(host) <= 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError("请输入节点域名或 IP 地址")
    return host


def node_address_prefix(host):
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def current_node_host(node):
    row = db.execute("select public_host,public_ip from nodes where id=%s for share", (node["id"],)).fetchone()
    return (row[0] or row[1]) if row else node_public_host(node)


def node_is_reachable(node):
    if not node["enabled"] or not node["last_seen"] or not node["api_ok"] or not node["api_checked_at"]:
        return False
    try:
        seen = datetime.fromisoformat(node["last_seen"])
        checked = datetime.fromisoformat(node["api_checked_at"])
        return (now_utc() - seen).total_seconds() <= HEARTBEAT_MAX_AGE and (now_utc() - checked).total_seconds() <= HEARTBEAT_MAX_AGE * 2
    except ValueError:
        return False


def is_healthy(node):
    return (
        node.get("state", "online") == "online"
        and node_is_reachable(node)
        and node.get("memory_usage", 0) < 95
        and node.get("disk_usage", 0) < 95
    )


def locked_node_capacity(connection, node_id, requested_slots=1):
    """Call inside the transaction that reserves capacity for a new instance."""
    if not isinstance(requested_slots, int) or requested_slots < 1:
        return False
    node = connection.execute(
        """select id,api_url,capacity,active_instances,enabled,state,last_seen,api_ok,api_checked_at
        from nodes where id=%s for update""", (node_id,),
    ).fetchone()
    if not node:
        return False
    keys = ("id", "api_url", "capacity", "active_instances", "enabled", "state", "last_seen", "api_ok", "api_checked_at")
    node = dict(zip(keys, node))
    if not is_healthy(node):
        return False
    resources = connection.execute("select memory_usage,disk_usage from nodes where id=%s", (node_id,)).fetchone()
    if resources and max(resources) >= 95:
        return False
    occupied = connection.execute(
        """select count(*) from instances where node_id=%s and status in ('creating','active','paused','stopping','renewing')""",
        (node_id,),
    ).fetchone()[0]
    incoming = connection.execute(
        """select count(*) from jobs where node_id=%s and job_type='migrate' and phase='prepare'
        and status in ('pending','running','needs_attention')""", (node_id,),
    ).fetchone()[0]
    return max(occupied, node["active_instances"]) + incoming + requested_slots <= node["capacity"]


def probe_node(node):
    secret = NODE_SECRETS.get(node["id"])
    success = False
    active = node["active_instances"]
    if secret and hashlib.sha256(secret.encode()).hexdigest() == node["token_hash"]:
        try:
            _, health = node_request(node, "GET", "/v1/health")
            success = health.get("node_id") == node["id"]
            if success:
                active = max(0, int(health.get("active_instances", active)))
        except (OSError, RuntimeError, ValueError, TypeError):
            pass
    checked_at = now_utc().isoformat(timespec="seconds")
    with db_lock:
        db.execute("update nodes set api_ok=%s,api_checked_at=%s,active_instances=%s where id=%s", (success, checked_at, active, node["id"]))


def probe_nodes():
    nodes = node_rows()
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(probe_node, node) for node in nodes]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                logging.exception("Node API probe failed")


def node_probe_loop():
    while True:
        try:
            probe_nodes()
        except Exception:
            logging.exception("Node health probe loop failed")
        threading.Event().wait(60)


class SelectedNodeUnavailable(RuntimeError):
    pass


def schedulable_node_candidates():
    # Nodes publish health every 30 seconds. Use the last heartbeat instead of
    # synchronously probing each node on the customer redemption request.
    candidates = [node for node in node_rows() if is_healthy(node)]
    if not candidates:
        return [], {}, False
    with db_lock:
        counts = dict(db.execute("select node_id,count(*) from instances where status in ('creating','active','paused','stopping','renewing') group by node_id").fetchall())
        incoming = dict(db.execute("""select node_id,count(*) from jobs where job_type='migrate' and phase='prepare'
            and status in ('pending','running','needs_attention') group by node_id""").fetchall())
    for node in candidates:
        counts[node["id"]] = max(counts.get(node["id"], 0), node["active_instances"]) + incoming.get(node["id"], 0)
    candidates = available_nodes(candidates, counts)
    return candidates, counts, True


def redeem_node_options():
    """Return only schedulable node data safe for the public redemption page."""
    candidates, counts, _ = schedulable_node_candidates()
    if not candidates:
        return []
    node_ids = [node["id"] for node in candidates]
    with db_lock:
        traffic_rows = db.execute(
            """select node_id,sum(traffic_upload_rate),sum(traffic_download_rate),max(traffic_sampled_at)
               from instances where node_id=any(%s) and status='active'
                 and traffic_sampled_at > now() - (%s * interval '1 second')
               group by node_id""",
            (node_ids, TRAFFIC_SAMPLE_INTERVAL_SECONDS * 2),
        ).fetchall()
        active_rows = db.execute(
            "select node_id,count(*) from instances where node_id=any(%s) and status='active' group by node_id",
            (node_ids,),
        ).fetchall()
    traffic = {}
    for node_id, upload_bytes, download_bytes, sampled_at in traffic_rows:
        traffic[node_id] = (
            float(upload_bytes) if upload_bytes is not None else None,
            float(download_bytes) if download_bytes is not None else None,
            sampled_at.isoformat(timespec="seconds") if sampled_at else None,
        )
    active_counts = dict(active_rows)
    options = []
    for node in candidates:
        upload_bytes, download_bytes, sampled_at = traffic.get(node["id"], (None, None, None))
        has_active_instances = max(int(node["active_instances"]), active_counts.get(node["id"], 0)) > 0
        if not has_active_instances:
            upload_bytes = 0.0
            download_bytes = 0.0
            bandwidth_percent = 0.0
            bandwidth_overloaded = False
        elif sampled_at is not None and (upload_bytes is not None or download_bytes is not None):
            peak_bps = max(upload_bytes or 0, download_bytes or 0) * 8
            bandwidth_percent_raw = peak_bps / (node["bandwidth_mbps"] * 1_000_000) * 100
            bandwidth_percent = min(100.0, bandwidth_percent_raw)
            bandwidth_overloaded = bandwidth_percent_raw > 100
        else:
            bandwidth_percent = None
            bandwidth_overloaded = False
        options.append({
            "id": node["id"],
            "name": node["name"],
            "priority": int(node.get("priority", 1)),
            "active_instances": counts[node["id"]],
            "capacity": node["capacity"],
            "bandwidth_mbps": node["bandwidth_mbps"],
            "bandwidth_percent": bandwidth_percent,
            "bandwidth_overloaded": bandwidth_overloaded,
            "memory_usage": float(node["memory_usage"]),
            "upload_bytes_per_second": upload_bytes,
            "download_bytes_per_second": download_bytes,
            "sampled_at": sampled_at,
        })
    return options


def choose_node(client_ip=None, requested_node_id=None):
    candidates, counts, has_healthy_nodes = schedulable_node_candidates()
    if not candidates:
        if requested_node_id:
            raise SelectedNodeUnavailable("所选节点暂不可用或容量已满")
        if not has_healthy_nodes:
            raise RuntimeError("No healthy radar nodes are available")
        raise RuntimeError("All healthy radar nodes are at capacity")
    if requested_node_id:
        selected = next((node for node in candidates if node["id"] == requested_node_id), None)
        if selected is None:
            raise SelectedNodeUnavailable("所选节点暂不可用或容量已满")
        return selected
    highest_priority = min(int(node.get("priority", 1)) for node in candidates)
    priority_candidates = [
        node for node in candidates if int(node.get("priority", 1)) == highest_priority
    ]
    return select_node(priority_candidates, counts, client_ip)


def instance_has_migration(instance_id, preparing_only=False):
    phase_filter = " and phase='prepare'" if preparing_only else ""
    return db.execute(
        "select 1 from jobs where instance_id=%s and job_type='migrate' "
        "and status in ('pending','running','cleanup','needs_attention')" + phase_filter,
        (instance_id,),
    ).fetchone() is not None


def expire_due_instances():
    current = now_utc().isoformat(timespec="seconds")
    with db_lock:
        expired = db.execute("select id,license_id,node_id,status from instances where status in ('active','paused') and expires_at<=%s", (current,)).fetchall()
    for instance_id, license_id, initial_node_id, initial_status in expired:
        try:
            nodes = {node["id"]:node for node in node_rows()}
            with db_lock, db.transaction():
                due = db.execute(
                    "select node_id,status from instances where id=%s and status in ('active','paused') and expires_at<=%s for update",
                    (instance_id, current),
                ).fetchone()
                if not due or due[0] != initial_node_id or due[0] not in nodes or due[1] != initial_status or instance_has_migration(instance_id, preparing_only=True):
                    continue
                if due[1] == "active":
                    try:
                        node_request(nodes[due[0]], "POST", f"/v1/instances/{instance_id}/stop")
                    except NodeRequestError as error:
                        if error.status != 404 or error.error_code != "instance_not_found":
                            raise
                        missing_container = True
                    else:
                        missing_container = False
                else:
                    missing_container = False
                expired_at = now_utc()
                db.execute(
                    """update instances set status='expired',cleanup_after=%s,container_cleaned_at=%s
                       where id=%s and status=%s""",
                    (
                        expired_at if missing_container else expired_at + EXPIRED_CONTAINER_RETENTION,
                        expired_at if missing_container else None,
                        instance_id, due[1],
                    ),
                )
                db.execute("update licenses set status='expired' where id=%s and status='used'", (license_id,))
        except (RuntimeError, OSError, urllib.error.URLError):
            logging.exception("Could not expire cluster instance %s", instance_id)

    cleanup_cutoff = now_utc()
    with db_lock:
        cleanup_candidates = db.execute(
            """select i.id,i.node_id from instances i
               where i.status='expired' and i.cleanup_after<=%s and i.container_cleaned_at is null
               and not exists (select 1 from payment_orders p where p.target_license_id=i.license_id and p.status='pending')""",
            (cleanup_cutoff,),
        ).fetchall()
    nodes = {node["id"]: node for node in node_rows()}
    for instance_id, initial_node_id in cleanup_candidates:
        try:
            with db_lock, db.transaction():
                due = db.execute(
                    """select node_id from instances i where id=%s and status='expired'
                       and cleanup_after<=%s and container_cleaned_at is null
                       and not exists (select 1 from payment_orders p where p.target_license_id=i.license_id and p.status='pending')
                       for update""",
                    (instance_id, cleanup_cutoff),
                ).fetchone()
                if not due or due[0] != initial_node_id or due[0] not in nodes or instance_has_migration(instance_id):
                    continue
                node_request(nodes[due[0]], "DELETE", f"/v1/instances/{instance_id}")
                db.execute(
                    "update instances set container_cleaned_at=%s where id=%s and status='expired' and container_cleaned_at is null",
                    (now_utc(), instance_id),
                )
        except (RuntimeError, OSError, urllib.error.URLError):
            logging.exception("Could not clean expired cluster container %s", instance_id)


def extend_instance(activation_code, days, renewal_code=None):
    activation = find_license(activation_code, "activation")
    renewal = find_license(renewal_code, "renewal") if renewal_code else None
    if not activation:
        raise ValueError("原卡密没有可续期的实例")
    return extend_instance_by_id(activation[0], days, renewal[0] if renewal else None)


def extend_instance_by_code(activation_code, days):
    with db_lock:
        activation = find_license(activation_code, "activation")
    if not activation:
        raise ValueError("开通卡密无效或不存在")
    if activation[2] not in ("used", "expired"):
        raise ValueError("这张开通卡密尚未兑换，暂时没有可续期的实例")
    return extend_instance_by_id(activation[0], days)


def renewal_instance_details(activation_code):
    with db_lock:
        activation = find_license(activation_code, "activation")
        if not activation or activation[2] not in ("used", "expired"):
            raise ValueError("原开通卡密无效或尚未开通")
        instance = db.execute(
            """select i.id,i.address,i.expires_at,i.status,n.name from instances i
               join nodes n on n.id=i.node_id where i.license_id=%s
               and i.status in ('active','paused','expired')""",
            (activation[0],),
        ).fetchone()
    if not instance:
        raise ValueError("没有找到这张开通卡密对应的实例")
    instance_id, address, expires_at, status, node_name = instance
    return {
        "id": instance_id,
        "address": address or "—",
        "expires_at": expires_at or "",
        "status": status,
        "node_name": node_name,
    }


def extend_instance_by_id(activation_id, days, renewal_id=None):
    nodes = {node["id"]:node for node in node_rows()}
    with db_lock, db.transaction():
        if renewal_id is not None:
            renewal_row = db.execute(
                "select days from licenses where id=%s and kind='renewal' and status='new' for update",
                (renewal_id,),
            ).fetchone()
            if not renewal_row:
                raise ValueError("续期卡密无效或已使用")
            days = renewal_row[0]
        target = db.execute(
            """select i.id,i.address,i.expires_at,i.status,i.node_id,i.container_cleaned_at from licenses l
            join instances i on i.license_id=l.id where l.id=%s and l.kind='activation'
            and l.status in ('used','expired') and i.status in ('active','paused','expired')
            for update of i""",
            (activation_id,),
        ).fetchone()
        if not target:
            raise ValueError("原卡密没有可续期的实例")
        instance_id, address, expires_at, status, node_id, container_cleaned_at = target
        if instance_has_migration(instance_id):
            raise ValueError("实例正在更换节点，请在迁移任务结束后续期")
        if container_cleaned_at is not None:
            raise ValueError("该实例已过期清理，无法恢复原容器续期")
        now = now_utc()
        previous_expiry = datetime.fromisoformat(expires_at) if expires_at else now
        if previous_expiry.tzinfo is None:
            previous_expiry = previous_expiry.replace(tzinfo=timezone.utc)
        if status == "expired" or previous_expiry <= now:
            node = nodes.get(node_id)
            if not node:
                raise ValueError("关联节点不存在，续期失败")
            try:
                node_request(node, "POST", f"/v1/instances/{instance_id}/start")
            except NodeRequestError as error:
                if error.status == 404 and error.error_code == "instance_not_found":
                    raise ValueError("原雷达容器已删除，无法保留原地址续期") from error
                raise ValueError("原雷达容器恢复失败，续期期限未修改") from error
            except (OSError, RuntimeError) as error:
                raise ValueError("无法确认雷达容器已恢复，续期期限未修改") from error
        expiry = (max(previous_expiry, now) + timedelta(days=days)).astimezone(timezone.utc).isoformat(timespec="seconds")
        next_status = "paused" if status == "paused" and previous_expiry > now else "active"
        db.execute("update instances set expires_at=%s,status=%s,cleanup_after=null,container_cleaned_at=null where id=%s", (expiry, next_status, instance_id))
        db.execute("update licenses set status='used' where id=%s and status='expired'", (activation_id,))
        if renewal_id is not None:
            db.execute("update licenses set status='used' where id=%s", (renewal_id,))
    return address, expiry, days


def bulk_extend_instances(license_ids, days):
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise ValueError("续期天数必须是 1 到 3650 的整数")
    if not 1 <= days <= 3650:
        raise ValueError("续期天数必须是 1 到 3650 的整数")

    selected_ids = list(dict.fromkeys(str(value).strip() for value in (license_ids or []) if str(value).strip()))
    if not 1 <= len(selected_ids) <= 100:
        raise ValueError("请选择 1 到 100 个开通卡密进行批量加时")

    successes = []
    failures = []
    for license_id in selected_ids:
        try:
            address, expires_at, applied_days = extend_instance_by_id(license_id, days)
            successes.append((license_id, address, expires_at, applied_days))
        except ValueError as error:
            failures.append((license_id, str(error)))
    return successes, failures


def set_instance_paused(license_id, paused):
    nodes = {node["id"]: node for node in node_rows()}
    with db_lock, db.transaction():
        row = db.execute(
            """select i.id,i.node_id,i.status,i.expires_at from instances i join licenses l on l.id=i.license_id
            where i.license_id=%s and i.status in ('active','paused') and l.status='used'
            and l.kind='activation' for update of i,l""",
            (license_id,),
        ).fetchone()
        if not row:
            raise ValueError("没有可暂停或恢复的雷达实例")
        instance_id, node_id, instance_status, expires_at = row
        if expires_at and datetime.fromisoformat(expires_at) <= now_utc():
            raise ValueError("实例已到期，请续期后再恢复")
        if instance_has_migration(instance_id):
            raise ValueError("实例正在更换节点，请在迁移任务结束后操作")
        target_status = "paused" if paused else "active"
        operation = "stop" if paused else "start"
        if instance_status == target_status:
            return target_status
        if node_id not in nodes:
            raise ValueError("实例所属节点不存在")
        try:
            node_request(nodes[node_id], "POST", f"/v1/instances/{instance_id}/{operation}")
        except NodeRequestError as error:
            message = "节点停止实例失败，状态未修改" if paused else "节点启动实例失败，状态未修改"
            raise ValueError(message) from error
        except (RuntimeError, OSError) as error:
            message = "无法确认节点已停止实例，请稍后重试" if paused else "无法确认节点已恢复实例，请稍后重试"
            raise ValueError(message) from error
        db.execute("update instances set status=%s where id=%s", (target_status, instance_id))
        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values('admin',%s,'instance',%s,%s::jsonb)",
            ("pause_instance" if paused else "resume_instance", instance_id, json.dumps({"license_id": license_id})),
        )
    return target_status


def delete_license(license_id):
    with db_lock, db.transaction():
        license_row = db.execute(
            "select id,kind,status,code_prefix from licenses where id=%s for update",
            (license_id,),
        ).fetchone()
        if not license_row:
            raise ValueError("卡密不存在或已删除")
        _, kind, license_status, code_prefix = license_row
        instance = db.execute(
            "select id,node_id,status from instances where license_id=%s for update",
            (license_id,),
        ).fetchone()
        instance_id = None
        node_id = None
        if instance:
            instance_id, node_id, instance_status = instance
            if instance_status in ("creating", "stopping", "renewing"):
                raise ValueError("实例正在处理中，请稍后再删除")
            if instance_has_migration(instance_id):
                raise ValueError("实例正在更换节点，请在迁移任务结束后删除")
            if instance_status in ("active", "paused", "expired"):
                node = db.execute("select id,api_url from nodes where id=%s", (node_id,)).fetchone()
                if not node:
                    raise ValueError("实例所属节点不存在，无法确认容器已删除")
                try:
                    node_request({"id": node[0], "api_url": node[1]}, "DELETE", f"/v1/instances/{instance_id}")
                except NodeRequestError as error:
                    raise ValueError("节点删除失败，卡密和实例记录未修改") from error
                except (RuntimeError, OSError) as error:
                    raise ValueError("无法确认节点已删除容器，请稍后重试") from error
            elif instance_status != "revoked":
                raise ValueError("实例状态不允许删除")
        elif kind == "activation" and license_status in ("used", "expired", "creating"):
            raise ValueError("卡密关联的实例记录不存在，暂不能删除")

        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values('admin','delete_license','license',%s,%s::jsonb)",
            (license_id, json.dumps({"kind": kind, "status": license_status, "code_prefix": code_prefix,
                                     "instance_id": instance_id, "node_id": node_id})),
        )
        if instance_id:
            db.execute("delete from instances where id=%s", (instance_id,))
        db.execute("delete from licenses where id=%s", (license_id,))
    return instance_id is not None


def forget_unreachable_instance(license_id):
    """Remove panel records only after the operator manually removes an unreachable source container."""
    with db_lock:
        preview = db.execute(
            "select i.id,i.node_id,n.api_url from instances i join nodes n on n.id=i.node_id where i.license_id=%s",
            (license_id,),
        ).fetchone()
    if not preview:
        raise ValueError("卡密关联的实例记录不存在")
    instance_id, expected_node_id, api_url = preview
    try:
        node_request({"id": expected_node_id, "api_url": api_url}, "GET", "/v1/health")
    except (NodeRequestError, RuntimeError, OSError, urllib.error.URLError):
        pass
    else:
        raise ValueError("节点控制 API 当前可用，请使用常规删除以确认容器已删除")

    with db_lock, db.transaction():
        license_row = db.execute(
            "select id,kind,status,code_prefix from licenses where id=%s for update", (license_id,),
        ).fetchone()
        if not license_row:
            raise ValueError("卡密不存在或已删除")
        _, kind, license_status, code_prefix = license_row
        instance = db.execute(
            "select id,node_id,status,container_name,container_id from instances where license_id=%s for update",
            (license_id,),
        ).fetchone()
        if not instance:
            raise ValueError("卡密关联的实例记录不存在")
        instance_id, node_id, instance_status, container_name, container_id = instance
        if node_id != expected_node_id:
            raise ValueError("实例所属节点已变化，请刷新后重试")
        if instance_status not in ("active", "paused", "expired"):
            raise ValueError("实例状态不允许移除记录")
        if instance_has_migration(instance_id):
            raise ValueError("实例正在迁移，请先处理迁移任务")
        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values('admin','forget_unreachable_instance','instance',%s,%s::jsonb)",
            (instance_id, json.dumps({"license_id": license_id, "node_id": node_id,
                                      "container_name": container_name, "container_id": container_id,
                                      "warning": "container removal was confirmed manually"})),
        )
        db.execute("delete from instances where id=%s", (instance_id,))
        db.execute("delete from licenses where id=%s", (license_id,))
    return True


def refresh_node_traffic():
    """Persist byte counters and rates between fresh samples of the same container."""
    for node in node_rows():
        if not node_is_reachable(node):
            continue
        try:
            _, traffic = node_request(node, "GET", "/v1/traffic")
            with db_lock, db.transaction():
                sampled = now_utc()
                for instance_id, values in traffic.items():
                    rx, tx = int(values["rx_bytes"]), int(values["tx_bytes"])
                    # Match the physical container so a delayed sample from a
                    # previous deployment cannot overwrite the current counters.
                    container_id = values.get("container_id")
                    if not container_id:
                        continue
                    if not all(0 <= amount < 2**63 for amount in (rx, tx)):
                        continue
                    previous = db.execute(
                        """select traffic_rx,traffic_tx,traffic_sampled_at
                           from instances where id=%s and node_id=%s and container_id=%s and status='active' for update""",
                        (instance_id, node["id"], container_id),
                    ).fetchone()
                    if not previous:
                        continue
                    old_rx, old_tx, old_sample = previous
                    elapsed = (sampled - old_sample).total_seconds() if old_sample else 0
                    max_sample_gap = TRAFFIC_SAMPLE_INTERVAL_SECONDS * 3
                    up = (tx - old_tx) / elapsed if 0 < elapsed <= max_sample_gap and tx >= old_tx else None
                    down = (rx - old_rx) / elapsed if 0 < elapsed <= max_sample_gap and rx >= old_rx else None
                    db.execute(
                        """update instances set traffic_rx=%s,traffic_tx=%s,traffic_sampled_at=%s,
                           traffic_upload_rate=%s,traffic_download_rate=%s where id=%s""",
                        (rx, tx, sampled, up, down, instance_id),
                    )
        except (RuntimeError, OSError, ValueError, KeyError, TypeError):
            logging.exception("Could not collect traffic for node %s", node["id"])


def expire_instances():
    while True:
        try:
            expire_due_instances()
        except Exception:
            logging.exception("Instance expiry loop failed")
        threading.Event().wait(30)


def traffic_loop():
    while True:
        try:
            refresh_node_traffic()
        except Exception:
            logging.exception("Traffic collection loop failed")
        threading.Event().wait(TRAFFIC_SAMPLE_INTERVAL_SECONDS)


MIGRATION_MAX_ATTEMPTS = 4


def enqueue_migration(license_id, expected_source, target_id):
    """Reserve one migration and one target slot before any node side effects."""
    if not license_id or not expected_source or not target_id or expected_source == target_id:
        raise ValueError("请选择其他目标节点")
    with db_lock, db.transaction():
        if not locked_node_capacity(db, target_id):
            raise ValueError("目标节点离线、暂停调度或容量已满")
        instance = db.execute(
            "select id,node_id,status,expires_at,container_id,port from instances where license_id=%s for update",
            (license_id,),
        ).fetchone()
        if not instance or instance[1] != expected_source:
            raise ValueError("实例或源节点已变化，请刷新列表")
        instance_id, source_id, status, expires_at, container_id, source_port = instance
        if status != "active" or not expires_at or datetime.fromisoformat(expires_at) <= now_utc():
            raise ValueError("只有未到期的运行实例可以更换节点")
        if not re.fullmatch(r"[0-9a-f]{64}", container_id or ""):
            raise ValueError("当前实例缺少可验证的 Docker 容器 ID")
        job_id = secrets.token_hex(16)
        inserted = db.execute(
            """insert into jobs(id,job_type,idempotency_key,license_id,instance_id,node_id,source_node_id,source_container_id,source_port,status,created_at)
            values(%s,'migrate',%s,%s,%s,%s,%s,%s,%s,'pending',%s) on conflict do nothing returning id""",
            (job_id, job_id, license_id, instance_id, target_id, source_id, container_id, source_port,
             now_utc().isoformat(timespec="seconds")),
        ).fetchone()
        if not inserted:
            raise ValueError("该实例已有迁移或旧容器清理任务")
    return job_id


def enqueue_migration_batch(license_ids, target_id):
    """Atomically reserve a target slot and enqueue one migration per instance."""
    selected_ids = list(dict.fromkeys(str(value).strip() for value in license_ids if str(value).strip()))
    if not 1 <= len(selected_ids) <= 100:
        raise ValueError("请选择 1 到 100 个开通卡密进行迁移")
    if not target_id:
        raise ValueError("请选择目标节点")

    with db_lock, db.transaction():
        if not locked_node_capacity(db, target_id, requested_slots=len(selected_ids)):
            raise ValueError("目标节点离线、暂停调度或剩余容量不足")

        instances = db.execute(
            """select l.id,i.id,i.node_id,l.status,i.status,i.expires_at,i.container_id,i.port
               from licenses l join instances i on i.license_id=l.id
               where l.id=any(%s) and l.kind='activation'
               order by l.id for update of l,i""",
            (selected_ids,),
        ).fetchall()
        if len(instances) != len(selected_ids):
            raise ValueError("所选卡密中包含不存在或未开通的实例，请刷新后重试")

        timestamp = now_utc().isoformat(timespec="seconds")
        jobs = []
        for license_id, instance_id, source_id, license_status, instance_status, expires_at, container_id, source_port in instances:
            if license_status != "used" or instance_status != "active":
                raise ValueError("批量迁移仅支持已开通且正在运行的实例")
            if source_id == target_id:
                raise ValueError("目标节点与所选实例的当前节点相同")
            if not expires_at or datetime.fromisoformat(expires_at) <= now_utc():
                raise ValueError("所选实例中包含已到期的服务")
            if not re.fullmatch(r"[0-9a-f]{64}", container_id or ""):
                raise ValueError("所选实例中有容器身份无法验证的项目")
            job_id = secrets.token_hex(16)
            jobs.append((job_id, license_id, instance_id, source_id, container_id, source_port))

        for job_id, license_id, instance_id, source_id, container_id, source_port in jobs:
            inserted = db.execute(
                """insert into jobs(id,job_type,idempotency_key,license_id,instance_id,node_id,
                   source_node_id,source_container_id,source_port,status,created_at)
                   values(%s,'migrate',%s,%s,%s,%s,%s,%s,%s,'pending',%s)
                   on conflict do nothing returning id""",
                (job_id, job_id, license_id, instance_id, target_id, source_id, container_id, source_port, timestamp),
            ).fetchone()
            if not inserted:
                raise ValueError("所选实例中有项目已在迁移或等待容器清理，请刷新后重试")
    return [job_id for job_id, *_ in jobs]


def migration_source_matches(instance, source_id, container_id):
    return bool(instance and instance[0] == source_id and instance[1] == "active" and instance[2] == container_id
                and instance[3] and datetime.fromisoformat(instance[3]) > now_utc())


def claim_migration_phase(connection, job):
    job_id, instance_id, source_id, _, container_id, source_port, phase, status, attempts, next_attempt = job
    if phase == "prepare":
        with connection.transaction():
            instance = connection.execute(
                "select node_id,status,container_id,expires_at from instances where id=%s for update", (instance_id,),
            ).fetchone()
            if not migration_source_matches(instance, source_id, container_id):
                connection.execute("""update jobs set phase='cancel',status='cleanup',attempts=0,
                    next_attempt_at=now(),error_message='源实例已过期或变化' where id=%s""", (job_id,))
                return "cancel", 0
    if status == "needs_attention" or next_attempt > now_utc():
        return None
    if phase == "prepare":
        connection.execute("update jobs set status='running' where id=%s", (job_id,))
    return phase, attempts


def perform_migration_phase(connection, job, phase):
    job_id, instance_id, source_id, target_id, container_id, source_port, *_ = job
    if phase in ("cleanup", "cancel"):
        cleanup_id = source_id if phase == "cleanup" else target_id
        node = next((item for item in node_rows() if item["id"] == cleanup_id), None)
        if not node:
            raise RuntimeError("清理节点记录不存在")
        query = f"container_id={container_id}" if phase == "cleanup" else f"migration_id={job_id}"
        node_request(node, "DELETE", f"/v1/instances/{instance_id}?{query}")
        connection.execute("update jobs set status=%s,finished_at=%s,error_message=null where id=%s",
                           ("succeeded" if phase == "cleanup" else "cancelled", now_utc().isoformat(timespec="seconds"), job_id))
        return

    target = next((item for item in node_rows() if item["id"] == target_id), None)
    if not target or not is_healthy(target):
        raise RuntimeError("目标节点暂时不可用")
    request_body = {"instance_id": instance_id, "migration_id": job_id}
    if source_port is not None:
        request_body["preferred_port"] = source_port
    _, created = node_request(target, "POST", "/v1/instances", request_body)
    port = created.get("port")
    new_container_id = created.get("container_id", "")
    if not re.fullmatch(r"[0-9a-f]{64}", new_container_id) or type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError("目标节点返回了无效的容器信息")

    with connection.transaction():
        host_row = connection.execute("select public_host,public_ip from nodes where id=%s for share", (target_id,)).fetchone()
        instance = connection.execute(
            "select node_id,status,container_id,expires_at from instances where id=%s for update", (instance_id,),
        ).fetchone()
        if not migration_source_matches(instance, source_id, container_id):
            connection.execute("""update jobs set phase='cancel',status='cleanup',attempts=0,
                next_attempt_at=now(),error_message='源实例已过期或变化' where id=%s""", (job_id,))
            return
        if not host_row or not (host := host_row[0] or host_row[1]):
            raise RuntimeError("目标节点未配置公网连接地址")
        address = f"{node_address_prefix(host)}:{port}"
        if source_port is None:
            result_message = f"目标节点随机分配端口 {port}"
        elif port == source_port:
            result_message = f"已沿用原端口 {port}"
        else:
            result_message = f"原端口 {source_port} 在目标节点不可用，已改用端口 {port}"
        connection.execute(
            """update instances set node_id=%s,container_id=%s,port=%s,public_host=%s,address=%s,container_name=%s,
            traffic_rx=0,traffic_tx=0,traffic_sampled_at=null,traffic_upload_rate=null,
            traffic_download_rate=null where id=%s""", (target_id, new_container_id, port, host, address, created.get("container_name"), instance_id),
        )
        connection.execute(
            """update jobs set phase='cleanup',status='cleanup',attempts=0,next_attempt_at=now(),error_message=null,
               target_port=%s,result_message=%s where id=%s""",
            (port, result_message, job_id),
        )
        connection.execute(
            """insert into audit_logs(actor,action,target_type,target_id,payload)
            values('admin','migrate_instance','instance',%s,%s::jsonb)""",
            (instance_id, json.dumps({"from": source_id, "to": target_id, "job_id": job_id})),
        )


def process_migration_jobs(connection):
    # A session lock on the worker's own connection permits recovery on restart
    # without running the same network side effects from two controller processes.
    lock_id = 87643627175282123
    if not connection.execute("select pg_try_advisory_lock(%s)", (lock_id,)).fetchone()[0]:
        return
    try:
        jobs = connection.execute("""select id,instance_id,source_node_id,node_id,source_container_id,source_port,phase,status,attempts,next_attempt_at
            from jobs j where job_type='migrate' and (
                (status in ('pending','running','cleanup') and next_attempt_at<=now())
                or (phase='prepare' and status in ('pending','running','needs_attention') and exists (
                    select 1 from instances i where i.id=j.instance_id and i.expires_at::timestamptz <= now()
                ))
            ) order by next_attempt_at,id limit 20""").fetchall()
        for job in jobs:
            claimed = claim_migration_phase(connection, job)
            if not claimed:
                continue
            phase, attempts = claimed
            try:
                perform_migration_phase(connection, job, phase)
            except (RuntimeError, OSError, KeyError, TypeError, ValueError) as error:
                attempts += 1
                status = "needs_attention" if attempts >= MIGRATION_MAX_ATTEMPTS else "pending" if phase == "prepare" else "cleanup"
                next_attempt = now_utc() + timedelta(seconds=15 * 2 ** min(attempts - 1, 3))
                connection.execute("""update jobs set status=%s,attempts=%s,next_attempt_at=%s,error_message=%s where id=%s""",
                                   (status, attempts, next_attempt, str(error)[:500], job[0]))
                logging.warning("Migration %s phase %s failed (attempt %s)", job[0], phase, attempts)
    finally:
        connection.execute("select pg_advisory_unlock(%s)", (lock_id,))


def confirm_manual_migration_cleanup(job_id):
    """Complete a migrated job after an administrator removes its old source container manually."""
    with db_lock, db.transaction():
        job = db.execute(
            "select instance_id,source_node_id,node_id,phase,status,target_port,result_message from jobs "
            "where id=%s and job_type='migrate' for update",
            (job_id,),
        ).fetchone()
        if not job:
            raise ValueError("没有找到迁移任务")
        instance_id, source_id, target_id, phase, status, target_port, result_message = job
        if phase != "cleanup" or status != "needs_attention":
            raise ValueError("只有目标已开通且旧容器清理失败的任务可以手动完成")
        current = db.execute("select node_id,status from instances where id=%s for update", (instance_id,)).fetchone()
        if not current or current[0] != target_id or current[1] != "active":
            raise ValueError("实例尚未切换到目标节点，不能完成迁移")
        manual_note = "已由管理员确认手动清理旧源容器"
        if result_message:
            manual_note = f"{result_message}；{manual_note}"
        db.execute(
            "update jobs set status='succeeded',finished_at=%s,error_message=null,result_message=%s where id=%s",
            (now_utc().isoformat(timespec="seconds"), manual_note, job_id),
        )
        db.execute(
            "insert into audit_logs(actor,action,target_type,target_id,payload) values('admin','confirm_manual_migration_cleanup','instance',%s,%s::jsonb)",
            (instance_id, json.dumps({"job_id": job_id, "source_node_id": source_id,
                                      "target_node_id": target_id, "target_port": target_port,
                                      "source_container_removal_confirmed": True})),
        )


def job_retry_loop():
    while True:
        try:
            with closing(connect_database()) as connection:
                process_migration_jobs(connection)
        except Exception:
            logging.exception("Migration worker failed")
        threading.Event().wait(5)


def provision_instance(node, instance_id, license_id, days):
    """Confirm a reserved instance, reusing its ID when a node response is lost."""
    with db_lock:
        claim = db.execute(
            """update instances set create_attempts=create_attempts+1,create_retry_at=now()+interval '120 seconds'
               where id=%s and status='creating' and create_retry_at<=now() returning create_attempts""",
            (instance_id,),
        ).fetchone()
    if not claim:
        return None
    attempts = claim[0]
    try:
        try:
            _, result = node_request(node, "POST", "/v1/instances", {"instance_id": instance_id})
        except (RuntimeError, OSError, ValueError):
            _, result = node_request(node, "GET", f"/v1/instances/{instance_id}")
        port = int(result["port"])
        if not 1 <= port <= 65535 or not result.get("container_id"):
            raise ValueError("Incomplete instance response")
        with db_lock, db.transaction():
            host = current_node_host(node)
            address = f"{node_address_prefix(host)}:{port}" if host else result["address"]
            expiry = (now_utc() + timedelta(days=days)).isoformat(timespec="seconds")
            confirmed = db.execute(
                """update instances set container_id=%s,port=%s,address=%s,public_host=%s,container_name=%s,
                   expires_at=%s,status='active'
                   where id=%s and status='creating' and create_attempts=%s""",
                (result["container_id"], port, address, host, result.get("container_name"), expiry, instance_id, attempts),
            )
            if confirmed.rowcount != 1:
                return None
            db.execute("update licenses set status='used' where id=%s and status='creating'", (license_id,))
        return AccessResult("开通成功", address, expiry)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        delay = min(300, 5 * 2 ** min(attempts, 6))
        with db_lock:
            db.execute(
                """update instances set create_retry_at=now()+%s*interval '1 second'
                   where id=%s and status='creating' and create_attempts=%s""",
                (delay, instance_id, attempts),
            )
        logging.warning("Instance %s could not be confirmed on node %s after attempt %s", instance_id, node["id"], attempts)
        return None


def process_pending_creations():
    with db_lock:
        pending = db.execute(
            """select i.id,i.license_id,i.node_id,l.days from instances i join licenses l on i.license_id=l.id
               where i.status='creating' and l.status='creating' and i.create_retry_at<=now()
               order by i.create_retry_at limit 12"""
        ).fetchall()
    if not pending:
        return
    nodes = {node["id"]: node for node in node_rows()}
    for instance_id, license_id, node_id, days in pending:
        node = nodes.get(node_id)
        if node and node_is_reachable(node):
            provision_instance(node, instance_id, license_id, days)
        else:
            with db_lock:
                db.execute(
                    """update instances set create_retry_at=now()+interval '30 seconds'
                       where id=%s and status='creating' and create_retry_at<=now()""",
                    (instance_id,),
                )


def provision_loop():
    while True:
        try:
            process_pending_creations()
        except Exception:
            logging.exception("Instance creation worker failed")
        threading.Event().wait(5)


def page(mode="redeem", message="", csrf_token="", results=(), error=False, enrollment_error=None, view="overview", activation_code="", admin_login_path=None, pending_admin_login_path=None, return_to=None):
    login_path = admin_login_path or ADMIN_LOGIN_PATH
    pending_login_path = ADMIN_PENDING_LOGIN_PATH if pending_admin_login_path is None else pending_admin_login_path
    if mode != "admin":
        with payment_settings_lock:
            payment_settings = dict(PAYMENT_SETTINGS)
        if mode == "buy":
            public_config = public_payment_settings(payment_settings)
            public_config["test_mode"] = PAYMENT_TEST_MODE
            return payment_shop_page(message, error, public_config, activation_code)
        node_options = ()
        if mode == "redeem":
            try:
                node_options = redeem_node_options()
            except Exception:
                logging.exception("Could not render current redeem node options")
        return customer_page(mode, message, results, error, node_options, activation_code, login_path, return_to or login_path)

    nodes = node_rows()
    with db_lock:
        stored_licenses = db.execute(
            """select l.id,l.code_prefix,l.days,l.kind,l.status,i.node_id,i.address,i.expires_at,i.traffic_rx,i.traffic_tx,i.id,
                      coalesce(i.container_name,left(i.container_id,12)),i.status,i.container_cleaned_at,l.code_encrypted
            from licenses l left join instances i on i.license_id=l.id
            order by l.created_at desc,l.id limit 300"""
        ).fetchall()
        licenses = []
        for row in stored_licenses:
            code = decrypt_card_code(row[-1])
            if row[-1] and code is None:
                logging.error("Could not decrypt stored card code for license %s", row[0])
            licenses.append((*row[:-1], code))
        node_counts = dict(db.execute(
            "select node_id,count(*) from instances where status in ('creating','active','paused') group by node_id"
        ).fetchall())
        valid_instance_count, unused_license_count = db.execute(
            """select
                (select count(*) from licenses l join instances i on i.license_id=l.id
                 where l.kind='activation' and l.status='used' and i.status in ('active','paused')
                   and i.expires_at::timestamptz > now()),
                (select count(*) from licenses where status='new')"""
        ).fetchone()
        license_counts = {
            "valid_instances": valid_instance_count,
            "new": unused_license_count,
        }
        migrations = db.execute("""select id,instance_id,source_node_id,node_id,phase,status,attempts,created_at,
            source_port,target_port,result_message,error_message
            from jobs where job_type='migrate'
            order by (status in ('pending','running','cleanup','needs_attention')) desc,created_at desc limit 50""").fetchall()
        payment_orders = db.execute("""select order_no,kind,days,base_amount,fee_amount,amount,method,status,provider_trade_no,failure_reason,created_at,paid_at,target_license_id
            from payment_orders order by created_at desc limit 50""").fetchall()
    with payment_settings_lock:
        payment_config = public_payment_settings(PAYMENT_SETTINGS)
    return admin_page(nodes, node_counts, licenses, license_counts, is_healthy, csrf_token, message, error, enrollment_error, migrations, view, login_path, pending_login_path, payment_config, payment_orders, PUBLIC_URL)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, message, *args):
        if args and isinstance(args[0], str) and "/redeem-result/" in args[0]:
            args = (re.sub(r"/redeem-result/\S*", "/redeem-result/[redacted]", args[0]), *args[1:])
        super().log_message(message, *args)

    def send_json(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_text(self, body, status=200):
        raw = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def send_page(self, body, status=200, headers=None):
        raw = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            values = value if isinstance(value, (tuple, list)) else (value,)
            for header_value in values:
                self.send_header(key, header_value)
        self.end_headers()
        self.wfile.write(raw)

    def token_from_cookie(self):
        value = self.headers.get("Cookie", "")
        tokens = []
        for item in value.split(";"):
            key, _, token = item.strip().partition("=")
            if key == "cluster_session":
                tokens.append(token)
        with session_lock:
            for token in reversed(tokens):
                if token in sessions:
                    return token
        return tokens[-1] if tokens else ""

    def is_admin(self):
        token = self.token_from_cookie()
        with session_lock:
            return token in sessions

    def safe_admin_return_path(self, candidate):
        return candidate if candidate in admin_route_views() else ADMIN_LOGIN_PATH

    def redirect_to_admin_login(self, return_path=None):
        target = self.safe_admin_return_path(return_path or ADMIN_LOGIN_PATH)
        location = ADMIN_LOGIN_PATH
        if target != ADMIN_LOGIN_PATH:
            location += "?return_to=" + quote(target, safe="")
        return self.send_page("", 303, {
            "Location": location,
            "Set-Cookie": (
                f"cluster_session=; Max-Age=0; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/",
                f"cluster_session=; Max-Age=0; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/admin",
            ),
        })

    def send_admin_page(self, message="", status=200, enrollment_error=None):
        session = self.token_from_cookie()
        with session_lock:
            csrf_token = sessions.get(session, "")
        if not csrf_token:
            return self.redirect_to_admin_login(getattr(self, "admin_return_path", ADMIN_LOGIN_PATH))
        return_to = getattr(self, "admin_return_path", "/admin")
        view = admin_route_views().get(return_to, "overview")
        return self.send_page(page("admin", message, csrf_token, error=status >= 400, enrollment_error=enrollment_error, view=view), status)

    def authenticate_admin(self, form):
        return_to = self.safe_admin_return_path(form.get("return_to", [ADMIN_LOGIN_PATH])[0])
        supplied = form.get("password", [""])[0]
        login_status = admin_login_status(self.client_ip(), supplied)
        if login_status == 429:
            return self.send_page(
                page("login", "登录尝试过于频繁，请稍后重试", return_to=return_to),
                429,
                {"Retry-After": str(LOGIN_WINDOW)},
            )
        if login_status == 403:
            return self.send_page(page("login", "密码不正确", return_to=return_to), 403)
        token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        with session_lock:
            sessions[token] = csrf_token
        return self.send_page("", 303, {
            "Location": return_to,
            "Set-Cookie": (
                f"cluster_session={token}; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/; Max-Age=28800",
                f"cluster_session=; Max-Age=0; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/admin",
            ),
        })

    def csrf_valid(self, form):
        session = self.token_from_cookie()
        with session_lock:
            expected = sessions.get(session)
        supplied = form.get("csrf_token", [""])[0]
        return bool(expected and supplied and hmac.compare_digest(expected, supplied))

    def client_ip(self):
        peer = ipaddress.ip_address(self.client_address[0])
        trusted = any(peer in network for network in TRUSTED_PROXY_NETWORKS)
        if trusted:
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")
            chain = []
            try:
                chain = [ipaddress.ip_address(value.strip()) for value in forwarded if value.strip()]
            except ValueError:
                chain = []
            candidate = peer
            for address in reversed(chain):
                if not any(candidate in network for network in TRUSTED_PROXY_NETWORKS):
                    break
                candidate = address
            return str(candidate)
        return str(peer)

    def read_form(self):
        size = min(int(self.headers.get("Content-Length", "0")), 65536)
        return parse_qs(self.rfile.read(size).decode(errors="replace"))

    def do_GET(self):
        if self.path == "/api/redeem-nodes":
            try:
                return self.send_json(200, {"nodes": redeem_node_options()})
            except psycopg.Error:
                logging.exception("Could not load public redeem node options")
                return self.send_json(503, {"error": "node availability is temporarily unavailable"})
        request_path = urlsplit(self.path).path
        if request_path == "/buy":
            self.send_response(303)
            self.send_header("Location", "/renew/pay")
            self.end_headers()
            return
        if request_path == "/renew/pay":
            return self.send_page(page("buy"))
        if request_path == "/payments/test":
            if not PAYMENT_TEST_MODE:
                return self.send_page("Not found", 404)
            order_no = parse_qs(urlsplit(self.path).query).get("order", [""])[0].strip()
            if not re.fullmatch(r"[A-Fa-f0-9]{32}", order_no):
                return self.send_page(page("buy", "测试订单编号无效", error=True), 400)
            with db_lock:
                row = db.execute(
                    """select p.order_no,p.kind,p.days,p.base_amount,p.fee_amount,p.amount,p.status,l.code_encrypted,
                              i.address,i.expires_at,p.method,p.target_license_id
                       from payment_orders p left join licenses l on l.id=p.fulfilled_license_id
                       left join instances i on i.license_id=p.target_license_id
                       where p.order_no=%s and p.provider='test'""",
                    (order_no,),
                ).fetchone()
            if not row:
                return self.send_page(page("buy", "没有找到本地模拟订单", error=True), 404)
            code = decrypt_card_code(row[7]) if row[7] else ""
            order = {
                "order_no": row[0], "kind": row[1], "kind_label": "雷达在线续期" if row[1] == "renewal" else "开通卡密",
                "days": row[2], "base_amount": row[3], "fee_amount": row[4], "amount": row[5], "status": row[6],
                "address": row[8], "expires_at": row[9], "method": row[10],
                "target_license_id": row[11],
            }
            return self.send_page(payment_order_page(order, code, test_mode=True, payment_method=row[10]))
        if request_path == "/payments/return":
            query = parse_qs(urlsplit(self.path).query)
            order_no = (query.get("out_trade_no") or query.get("order") or [""])[0].strip()
            if not re.fullmatch(r"[A-Fa-f0-9]{32}", order_no):
                return self.send_page(page("buy", "订单编号无效", error=True), 400)
            with db_lock:
                row = db.execute(
                    """select p.order_no,p.kind,p.days,p.base_amount,p.fee_amount,p.amount,p.status,p.failure_reason,l.code_encrypted,p.payment_qr_payload,
                              i.address,i.expires_at,p.method,p.target_license_id
                       from payment_orders p left join licenses l on l.id=p.fulfilled_license_id
                       left join instances i on i.license_id=p.target_license_id
                       where p.order_no=%s""",
                    (order_no,),
                ).fetchone()
            if not row:
                return self.send_page(page("buy", "没有找到该支付订单", error=True), 404)
            code = decrypt_card_code(row[8]) if row[8] else ""
            if row[8] and not code:
                logging.error("Could not decrypt paid card for payment order %s", order_no)
            order = {
                "order_no": row[0], "kind": row[1], "kind_label": "雷达在线续期" if row[1] == "renewal" else "开通卡密",
                "days": row[2], "base_amount": row[3], "fee_amount": row[4], "amount": row[5],
                "status": row[6], "failure_reason": row[7], "address": row[10], "expires_at": row[11], "method": row[12],
                "target_license_id": row[13],
            }
            qr_svg = qr_svg_data(row[9]) if row[9] and row[6] == "pending" else ""
            return self.send_page(payment_order_page(order, code, qr_svg=qr_svg, payment_method=row[12]))
        if request_path == "/payments/epay/notify":
            parameters = callback_parameters(parse_qs(urlsplit(self.path).query))
            try:
                acknowledgement = settle_epay_callback(parameters)
            except ValueError:
                logging.warning("Rejected invalid Epay GET callback")
                acknowledgement = "fail"
            return self.send_text(acknowledgement)
        if request_path in ("/admin/traffic", ADMIN_LOGIN_PATH.rstrip("/") + "/traffic"):
            if not self.is_admin():
                return self.send_json(403, {"error": "authentication required"})
            try:
                with db_lock:
                    rows = db.execute(
                        """select id,traffic_rx,traffic_tx,traffic_upload_rate,traffic_download_rate
                           from instances where status='active' and traffic_sampled_at > now() - (%s * interval '1 second')""",
                        (TRAFFIC_SAMPLE_INTERVAL_SECONDS * 2,),
                    ).fetchall()
            except psycopg.Error:
                return self.send_json(503, {"error": "traffic samples unavailable"})
            return self.send_json(200, {
                instance_id: {"rx": rx, "tx": tx, "up": up, "down": down}
                for instance_id, rx, tx, up, down in rows
            })
        if self.path == "/health":
            try:
                with db_lock:
                    if db.execute("select 1").fetchone() != (1,):
                        raise RuntimeError("database health query returned no result")
            except Exception:
                logging.exception("Controller health check failed")
                try:
                    reconnect_database()
                    with db_lock:
                        if db.execute("select 1").fetchone() != (1,):
                            raise RuntimeError("database health query returned no result after reconnect")
                except Exception:
                    logging.exception("Controller could not restore the PostgreSQL connection")
                    return self.send_json(503, {"status":"unavailable"})
            return self.send_json(200, {"status":"ok"})
        if self.path == "/node-agent.py":
            try:
                with open(os.path.join(os.path.dirname(__file__), "node_agent.py"), "rb") as agent:
                    raw = agent.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/x-python; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                self.send_error(404)
            return
        if self.path == "/install-node.sh":
            try:
                with open(os.path.join(os.path.dirname(__file__), "install-node.sh"), "rb") as installer:
                    raw = installer.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except OSError:
                self.send_error(404)
            return
        if self.path.startswith("/redeem-result/"):
            token = self.path.removeprefix("/redeem-result/")
            saved_result = REDEEM_RESULTS.get(token)
            if saved_result is None:
                return self.send_page(page("redeem", "兑换结果已失效，可用原卡密重新查询", error=True), 404)
            mode, results = saved_result
            return self.send_page(page(mode, results=results))
        request_path = urlsplit(self.path).path
        admin_view = admin_route_views().get(request_path)
        if admin_view:
            if not self.is_admin():
                if request_path == ADMIN_LOGIN_PATH:
                    requested_return = parse_qs(urlsplit(self.path).query).get("return_to", [ADMIN_LOGIN_PATH])[0]
                    return_to = self.safe_admin_return_path(requested_return)
                    return self.send_page(page("login", return_to=return_to))
                return self.redirect_to_admin_login(request_path)
            token = self.token_from_cookie()
            notice = ADMIN_NOTICES.pop(token, "")
            with session_lock:
                csrf_token = sessions.get(token, "")
            return self.send_page(page("admin", notice, csrf_token, view=admin_view))
        if request_path == "/renew":
            self.send_response(303)
            self.send_header("Location", "/renew/pay")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if request_path == "/admin" or request_path.startswith("/admin/"):
            return self.send_page("Not found", 404)
        if request_path.startswith(ADMIN_LOGIN_PATH.rstrip("/") + "/"):
            return self.send_page("Not found", 404)
        return self.send_page(page())

    def do_POST(self):
        global ADMIN_PENDING_LOGIN_PATH, PAYMENT_SETTINGS
        if self.path == "/api/node-heartbeat":
            supplied = self.headers.get("Authorization", "").removeprefix("Bearer ")
            try:
                data = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 8192)) or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("invalid heartbeat")
                node_id = str(data.get("node_id", ""))
                active = int(data.get("active_instances", 0))
                if not 0 <= active <= 2147483647:
                    raise ValueError("invalid instance count")
                resources = [resource_percentage(data.get(field)) for field in ("cpu_usage", "memory_usage", "disk_usage")]
                with db_lock:
                    row = db.execute("select token_hash,enabled from nodes where id=%s", (node_id,)).fetchone()
                    valid = row and row[1] and hmac.compare_digest(row[0], hashlib.sha256(supplied.encode()).hexdigest())
                    if valid:
                        db.execute(
                            """update nodes set last_seen=%s,active_instances=%s,cpu_usage=coalesce(%s,cpu_usage),
                               memory_usage=coalesce(%s,memory_usage),disk_usage=coalesce(%s,disk_usage) where id=%s""",
                            (now_utc().isoformat(timespec="seconds"), active, *resources, node_id),
                        )
                if not valid:
                    return self.send_json(403, {"error":"invalid node credentials"})
                return self.send_json(200, {"ok":True})
            except (ValueError, TypeError, json.JSONDecodeError):
                return self.send_json(400, {"error":"invalid heartbeat"})
        if self.path == "/api/node-enroll":
            try:
                data = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", "0")), 8192)) or b"{}")
                code = str(data.get("code", ""))
                node_id = str(data.get("node_id", ""))
                if not code or not node_id:
                    raise ValueError("missing enrollment fields")
                api_url = data.get("api_url", "")
                if not valid_node_api_url(api_url):
                    raise ValueError("node API must use HTTPS or a private HTTP address")
                secret = secrets.token_urlsafe(32)
                now = now_utc()
                previous_secret = NODE_SECRETS.get(node_id)
                try:
                    with db_lock, db.transaction():
                        row = db.execute("update enrollment_tokens set used_at=%s where token_hash=%s and node_id=%s and used_at is null and expires_at>%s returning name,public_ip,capacity,bandwidth_mbps,port_min,port_max,client_cidrs,api_url", (now,hashlib.sha256(code.encode()).hexdigest(),node_id,now)).fetchone()
                        if not row:
                            retry = db.execute("select e.used_at,e.api_url,n.token_hash,n.public_ip,n.port_min,n.port_max from enrollment_tokens e join nodes n on n.id=e.node_id where e.token_hash=%s and e.node_id=%s", (hashlib.sha256(code.encode()).hexdigest(),node_id)).fetchone()
                            stored_secret = NODE_SECRETS.get(node_id)
                            if not retry or not stored_secret or retry[0] is None or (now - retry[0]).total_seconds() > 120 or retry[1] != api_url or not hmac.compare_digest(retry[2], hashlib.sha256(stored_secret.encode()).hexdigest()):
                                self.send_json(403, {"error":"invalid or expired enrollment code"})
                                return
                            self.send_json(200, {"NODE_ID":node_id,"NODE_TOKEN":stored_secret,"NODE_PUBLIC_IP":retry[3],"NODE_PUBLIC_HOST":retry[3],"NODE_PORT_MIN":retry[4],"NODE_PORT_MAX":retry[5],"CONTROLLER_URL":PUBLIC_URL})
                            return
                        name, public_ip, capacity, bandwidth_mbps, port_min, port_max, client_cidrs, enrolled_api_url = row
                        if enrolled_api_url and api_url != enrolled_api_url:
                            raise ValueError("node API address does not match the enrollment command")
                        existing_node = db.execute(
                            "select api_url from nodes where id=%s for update", (node_id,),
                        ).fetchone()
                        if existing_node and existing_node[0] != api_url:
                            raise ValueError("node control API address cannot be changed after enrollment")
                        now_text = now.isoformat(timespec="seconds")
                        db.execute("insert into nodes(id,name,api_url,token_hash,public_ip,public_host,enabled,capacity,bandwidth_mbps,port_min,port_max,last_seen,active_instances,client_cidrs,created_at) values(%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s,%s,0,%s::jsonb,%s) on conflict(id) do update set name=excluded.name,token_hash=excluded.token_hash,public_ip=excluded.public_ip,public_host=excluded.public_host,enabled=1,capacity=excluded.capacity,bandwidth_mbps=excluded.bandwidth_mbps,port_min=excluded.port_min,port_max=excluded.port_max,last_seen=excluded.last_seen,client_cidrs=excluded.client_cidrs,api_ok=false,api_checked_at=null", (node_id,name,api_url,hashlib.sha256(secret.encode()).hexdigest(),public_ip,public_ip,capacity,bandwidth_mbps,port_min,port_max,now_text,json.dumps(client_cidrs),now_text))
                        NODE_SECRETS[node_id] = secret
                        save_node_secrets()
                except Exception:
                    if previous_secret is None:
                        NODE_SECRETS.pop(node_id, None)
                    else:
                        NODE_SECRETS[node_id] = previous_secret
                    try:
                        save_node_secrets()
                    except OSError:
                        logging.exception("Could not restore node credentials after registration failure")
                    raise
                return self.send_json(201, {"NODE_ID":node_id,"NODE_TOKEN":secret,"NODE_PUBLIC_IP":public_ip,"NODE_PUBLIC_HOST":public_ip,"NODE_PORT_MIN":port_min,"NODE_PORT_MAX":port_max,"CONTROLLER_URL":PUBLIC_URL})
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                return self.send_json(400, {"error":str(error)})
            except Exception:
                logging.exception("Node enrollment failed")
                return self.send_json(503, {"error":"node enrollment could not be saved"})
        request_path = urlsplit(self.path).path
        if request_path == "/payments/epay/notify":
            parameters = callback_parameters(self.read_form())
            try:
                acknowledgement = settle_epay_callback(parameters)
            except ValueError:
                logging.warning("Rejected invalid Epay POST callback")
                acknowledgement = "fail"
            return self.send_text(acknowledgement)
        if request_path == "/payments/test/confirm":
            if not PAYMENT_TEST_MODE:
                return self.send_page("Not found", 404)
            order_no = self.read_form().get("order_no", [""])[0].strip()
            if not re.fullmatch(r"[A-Fa-f0-9]{32}", order_no):
                return self.send_page("Invalid test order", 400)
            try:
                settle_test_payment(order_no)
            except ValueError as error:
                logging.warning("Could not settle local test payment %s: %s", order_no, error)
                return self.send_page("Test payment could not be completed", 409)
            self.send_response(303)
            self.send_header("Location", f"/payments/return?out_trade_no={order_no}")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        form = self.read_form()
        return_to = form.get("return_to", [ADMIN_LOGIN_PATH])[0]
        route_views = admin_route_views()
        self.admin_return_path = self.safe_admin_return_path(return_to)
        if request_path in route_views and not self.is_admin():
            if request_path == ADMIN_LOGIN_PATH and form.get("password"):
                return self.authenticate_admin(form)
            target = self.admin_return_path if request_path == ADMIN_LOGIN_PATH else request_path
            return self.redirect_to_admin_login(target)
        if request_path in ("/admin", ADMIN_LOGIN_PATH):
            if not self.is_admin():
                if request_path != ADMIN_LOGIN_PATH:
                    return self.send_page("Not found", 404)
                return self.authenticate_admin(form)
            if not self.csrf_valid(form):
                return self.send_admin_page("安全校验失败，请刷新页面后重试", 403)
            action = form.get("action", [""])[0]
            if action == "set_admin_login_path":
                try:
                    new_path = validate_admin_login_path(form.get("admin_login_path", [""])[0])
                except ValueError as error:
                    return self.send_admin_page(str(error), 400)
                password_status = admin_login_status(
                    self.client_ip(), form.get("current_password", [""])[0],
                )
                if password_status == 429:
                    return self.send_admin_page("密码校验尝试过于频繁，请稍后重试", 429)
                if password_status != 200:
                    return self.send_admin_page("当前密码不正确", 403)
                try:
                    with admin_login_path_lock:
                        ADMIN_PENDING_LOGIN_PATH = save_pending_admin_login_path(new_path)
                except OSError:
                    logging.exception("Could not save the pending administrator login path")
                    return self.send_admin_page("待生效登录入口保存失败，请稍后重试", 500)
                if ADMIN_PENDING_LOGIN_PATH:
                    return self.redirect_admin(f"已保存待生效入口：{ADMIN_PENDING_LOGIN_PATH}。退出登录后切换。")
                return self.redirect_admin(f"当前登录入口保持为：{ADMIN_LOGIN_PATH}")
            if action == "save_payment_settings":
                with payment_settings_lock:
                    previous = dict(PAYMENT_SETTINGS)
                settings = {
                    "enabled": "enabled" in form,
                    "gateway_url": form.get("gateway_url", [""])[0].strip(),
                    "merchant_id": form.get("merchant_id", [""])[0].strip(),
                    "epay_version": form.get("epay_version", ["v1"])[0].strip().lower(),
                    "merchant_key": form.get("merchant_key", [""])[0].strip() or previous.get("merchant_key", ""),
                    "private_key": form.get("private_key", [""])[0].strip() or previous.get("private_key", ""),
                    "platform_public_key": form.get("platform_public_key", [""])[0].strip() or previous.get("platform_public_key", ""),
                    "activation_price": previous.get("activation_price", "45.00"),
                    "renewal_price": form.get("renewal_price", ["45.00"])[0].strip(),
                    "fee_percent": form.get("fee_percent", [previous.get("fee_percent", "0.00")])[0].strip(),
                    "fee_fixed": form.get("fee_fixed", [previous.get("fee_fixed", "0.00")])[0].strip(),
                    "request_timeout_seconds": form.get("request_timeout_seconds", [previous.get("request_timeout_seconds", "30")])[0].strip(),
                }
                if any(len(settings[field]) > 16384 for field in ("merchant_key", "private_key", "platform_public_key")):
                    return self.send_admin_page("支付密钥内容过长", 400)
                try:
                    for price_field in ("renewal_price",):
                        price = Decimal(settings[price_field])
                        if not price.is_finite() or not Decimal("0") < price <= Decimal("100000"):
                            raise ValueError("套餐价格须为 0.01–100000 元")
                        settings[price_field] = f"{price:.2f}"
                    fee_percent = Decimal(settings["fee_percent"])
                    fee_fixed = Decimal(settings["fee_fixed"])
                    if not fee_percent.is_finite() or not Decimal("0") <= fee_percent <= Decimal("100"):
                        raise ValueError("手续费比例须为 0–100%")
                    if not fee_fixed.is_finite() or not Decimal("0") <= fee_fixed <= Decimal("100000"):
                        raise ValueError("固定手续费须为 0–100000 元")
                    settings["fee_percent"] = f"{fee_percent:.2f}"
                    settings["fee_fixed"] = f"{fee_fixed:.2f}"
                    request_timeout = int(settings["request_timeout_seconds"])
                    if not 5 <= request_timeout <= 120:
                        raise ValueError("易支付请求超时须为 5–120 秒")
                    settings["request_timeout_seconds"] = str(request_timeout)
                    if settings["enabled"]:
                        settings = validate_payment_settings(settings)
                        if urlsplit(PUBLIC_URL).scheme != "https":
                            raise ValueError("启用真实支付前，需把 PUBLIC_URL 配置为可公网访问的 HTTPS 域名并转发到此控制器")
                    elif settings["epay_version"] not in ("v1", "v2"):
                        raise ValueError("易支付接口版本只能选择 v1 或 v2")
                    save_payment_settings(PAYMENT_SETTINGS_PATH, settings)
                except (ValueError, OSError, InvalidOperation) as error:
                    logging.warning("Payment settings were rejected: %s", error)
                    return self.send_admin_page(str(error) or "支付套餐价格无效", 400)
                with payment_settings_lock:
                    PAYMENT_SETTINGS = settings
                return self.redirect_admin("易支付配置已保存" + ("，在线付款已启用" if settings["enabled"] else "，在线付款保持关闭"))
            if action == "set_instance_state":
                paused = form.get("paused", [""])[0]
                if paused not in ("0", "1"):
                    return self.send_admin_page("实例状态参数无效", 400)
                try:
                    instance_status = set_instance_paused(form.get("license_id", [""])[0].strip(), paused == "1")
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin("雷达实例已暂停，租期继续计算" if instance_status == "paused" else "雷达实例已恢复")
            if action == "delete_license":
                try:
                    deleted_instance = delete_license(form.get("license_id", [""])[0].strip())
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin("雷达实例和卡密已删除" if deleted_instance else "卡密已删除")
            if action == "change_admin_password":
                current_password = form.get("current_password", [""])[0]
                new_password = form.get("new_password", [""])[0]
                confirm_password = form.get("confirm_password", [""])[0]
                if not 12 <= len(new_password) <= 1024:
                    return self.send_admin_page("新密码长度须为 12 到 1024 个字符", 400)
                if not hmac.compare_digest(new_password.encode(), confirm_password.encode()):
                    return self.send_admin_page("两次输入的新密码不一致", 400)
                password_status = admin_login_status(self.client_ip(), current_password)
                if password_status == 429:
                    return self.send_admin_page("密码校验尝试过于频繁，请稍后重试", 429)
                if password_status != 200:
                    return self.send_admin_page("当前密码不正确", 403)
                try:
                    password_hash = PASSWORD_HASHER.hash(new_password)
                    save_admin_password_hash(password_hash)
                except OSError:
                    logging.exception("Could not save the administrator password hash")
                    return self.send_admin_page("密码保存失败，请稍后重试", 500)
                session = self.token_from_cookie()
                with session_lock:
                    if session not in sessions:
                        return self.send_page(page("login", "请重新登录"), 403)
                    sessions.clear()
                    sessions[session] = secrets.token_urlsafe(32)
                with login_lock:
                    login_attempts.pop(self.client_ip(), None)
                return self.redirect_admin("管理员密码已更新，其他登录会话已退出")
            if action == "set_node_enabled":
                node_id = form.get("node_id", [""])[0]
                enabled = form.get("enabled", [""])[0]
                if enabled not in ("0", "1"):
                    return self.send_admin_page("节点状态参数无效", 400)
                with db_lock:
                    result = db.execute("update nodes set state=%s,enabled=%s where id=%s", ("online" if enabled == "1" else "disabled", int(enabled), node_id))
                if result.rowcount != 1:
                    return self.send_admin_page("未找到该节点", 404)
                return self.redirect_admin(f"节点 {node_id} 已{'启用' if enabled == '1' else '停用'}")
            if action == "set_node_state":
                node_id = form.get("node_id", [""])[0]
                state = form.get("state", [""])[0]
                if state not in ("online", "draining", "maintenance", "offline", "disabled"):
                    return self.send_admin_page("节点状态参数无效", 400)
                with db_lock:
                    result = db.execute("update nodes set state=%s,enabled=%s where id=%s", (state, 0 if state == "disabled" else 1, node_id))
                if result.rowcount != 1:
                    return self.send_admin_page("未找到该节点", 404)
                return self.redirect_admin(f"节点 {node_id} 的调度状态已更新")
            if action == "delete_node":
                node_id = form.get("node_id", [""])[0].strip()
                try:
                    name = delete_node(node_id)
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                except (OSError, RuntimeError):
                    logging.exception("Could not completely remove node %s", node_id)
                    return self.send_admin_page("节点记录已删除，但凭证文件清理失败，请检查控制器日志", 500)
                return self.redirect_admin(f"节点 {name} 已从面板移除，服务器和 Docker 容器仍需单独处理")
            if action == "set_node_bandwidth":
                node_id = form.get("node_id", [""])[0]
                try:
                    bandwidth_mbps = int(form.get("bandwidth_mbps", [""])[0])
                except ValueError:
                    return self.send_admin_page("带宽上限须填写 1 到 100000 Mbps 的整数", 400)
                if not 1 <= bandwidth_mbps <= 100000:
                    return self.send_admin_page("带宽上限须填写 1 到 100000 Mbps 的整数", 400)
                with db_lock:
                    updated = db.execute("update nodes set bandwidth_mbps=%s where id=%s", (bandwidth_mbps, node_id))
                if not updated.rowcount:
                    return self.send_admin_page("未找到该节点", 404)
                return self.redirect_admin(f"节点 {node_id} 带宽上限已设置为 {bandwidth_mbps} Mbps")
            if action == "set_node_priority":
                node_id = form.get("node_id", [""])[0]
                try:
                    priority = int(form.get("priority", [""])[0])
                except ValueError:
                    return self.send_admin_page("优先级须填写 1 到 9999 之间的整数", 400)
                if not 1 <= priority <= 9999:
                    return self.send_admin_page("优先级须填写 1 到 9999 之间的整数", 400)
                with db_lock:
                    updated = db.execute("update nodes set priority=%s where id=%s", (priority, node_id))
                if not updated.rowcount:
                    return self.send_admin_page("未找到该节点", 404)
                return self.redirect_admin(f"节点 {node_id} 的优先级已设为 {priority}，数值越小越优先")
            if action == "set_node_host":
                node_id = form.get("node_id", [""])[0]
                try:
                    host = normalize_public_host(form.get("public_host", [""])[0])
                except ValueError as error:
                    return self.send_admin_page(str(error), 400)
                with db_lock, db.transaction():
                    updated = db.execute("update nodes set public_host=%s where id=%s", (host, node_id))
                    if updated.rowcount:
                        db.execute(
                            "update instances set public_host=%s,address=%s || ':' || port::text where node_id=%s and port is not null",
                            (host, node_address_prefix(host), node_id),
                        )
                if not updated.rowcount:
                    return self.send_admin_page("未找到该节点", 404)
                return self.redirect_admin(f"节点 {node_id} 的客户连接地址已更新")
            if action == "set_node_api_url":
                return self.send_admin_page("节点控制 API 仅允许查看，不能在面板中修改", 409)
            if action == "extend_instance":
                license_id = form.get("license_id", [""])[0].strip()
                try:
                    days = int(form.get("days", [""])[0])
                except ValueError:
                    days = 0
                if not 1 <= days <= 3650:
                    return self.send_admin_page("请输入 1 到 3650 天的续期期限", 400)
                try:
                    address, _, days = extend_instance_by_id(license_id, days)
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin(f"已为 {address} 续期 {days} 天")
            if action == "bulk_extend_instances":
                try:
                    successes, failures = bulk_extend_instances(
                        form.get("license_ids", []), form.get("days", [""])[0].strip(),
                    )
                except ValueError as error:
                    return self.send_admin_page(str(error), 400)
                days = int(form.get("days", ["0"])[0])
                message = (f"已为 {len(successes)} 个实例各增加 {days} 天" if successes
                           else f"没有实例成功增加 {days} 天")
                if failures:
                    details = "；".join(f"{license_id[:8]}：{reason}" for license_id, reason in failures[:8])
                    message += f"；{len(failures)} 个未完成"
                    if details:
                        message += f"（{details}）"
                    if len(failures) > 8:
                        message += f"等 {len(failures)} 项，请检查后重试"
                return self.redirect_admin(message)
            if action == "migrate_instance":
                try:
                    job_id = enqueue_migration(*(form.get(field, [""])[0].strip()
                                                 for field in ("license_id", "source_node_id", "target_node_id")))
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin(f"迁移任务已提交（{job_id[:12]}）")
            if action == "bulk_migrate_instances":
                try:
                    job_ids = enqueue_migration_batch(form.get("license_ids", []), form.get("target_node_id", [""])[0].strip())
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin(f"已提交 {len(job_ids)} 个迁移任务，可在迁移任务页面查看各实例进度")
            if action == "retry_migration":
                job_id = form.get("job_id", [""])[0]
                with db_lock:
                    retried = db.execute("""update jobs set status='pending',attempts=0,next_attempt_at=now(),error_message=null
                        where id=%s and job_type='migrate' and status='needs_attention'""", (job_id,))
                if not retried.rowcount:
                    return self.send_admin_page("没有可重试的迁移任务", 409)
                return self.redirect_admin("迁移任务已重新排队")
            if action == "confirm_manual_migration_cleanup":
                job_id = form.get("job_id", [""])[0].strip()
                try:
                    confirm_manual_migration_cleanup(job_id)
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin("已记录手动清理确认，迁移任务已完成")
            if action == "forget_unreachable_instance":
                license_id = form.get("license_id", [""])[0].strip()
                try:
                    forget_unreachable_instance(license_id)
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin("面板记录已移除。旧服务器容器需在该服务器上单独清理")
            if action in ("revoke_license", "revoke_instance"):
                try:
                    deleted_instance = delete_license(form.get("license_id", [""])[0].strip())
                except ValueError as error:
                    return self.send_admin_page(str(error), 409)
                return self.redirect_admin("雷达实例和卡密已删除" if deleted_instance else "卡密已删除")
            if action in ("delete_selected", "revoke_selected"):
                license_ids = list(dict.fromkeys(form.get("license_ids", [])))
                if not 1 <= len(license_ids) <= 300:
                    return self.send_admin_page("请选择本页要删除的卡密", 400)
                removed = 0
                instances_removed = 0
                failures = []
                for license_id in license_ids:
                    try:
                        if delete_license(license_id):
                            instances_removed += 1
                        removed += 1
                    except ValueError as error:
                        failures.append(f"{license_id[:8]}：{error}")
                message = f"已删除 {removed} 张卡密及 {instances_removed} 个雷达实例"
                if failures:
                    message += f"，{len(failures)} 张未能删除\n" + "\n".join(failures[:10])
                return self.redirect_admin(message)
            if action == "enroll":
                fields = {
                    "node_id": "", "name": "", "public_ip": "", "api_url": "",
                    "capacity": "100", "bandwidth_mbps": "100", "port_min": "9000", "port_max": "25000", "client_cidrs": "",
                }
                values = {field: form.get(field, [default])[0].strip() for field, default in fields.items()}
                node_id, name, public_ip, api_url = (values[field] for field in ("node_id", "name", "public_ip", "api_url"))
                field = "node_id"
                try:
                    if not node_id or not node_id.isascii() or not all(c.isalnum() or c in "-_" for c in node_id):
                        raise ValueError("节点 ID 只能使用字母、数字、短横线和下划线")
                    existing_node = db.execute("select api_url from nodes where id=%s", (node_id,)).fetchone()
                    if existing_node and existing_node[0] != api_url:
                        raise ValueError("该节点已登记，控制 API 地址不能修改")
                    field = "name"
                    if not name:
                        raise ValueError("请填写节点名称")
                    field = "public_ip"
                    public_ip = normalize_public_host(public_ip)
                    field = "api_url"
                    if not valid_node_api_url(api_url):
                        raise ValueError("控制 API 填私网 HTTP 地址，或使用 HTTPS 节点域名（支持自定义端口）；公网 HTTPS 域名会由安装程序配置 Caddy")
                    field = "capacity"
                    capacity = max(1, min(10000, int(values[field])))
                    field = "bandwidth_mbps"
                    bandwidth_mbps = int(values[field])
                    if not 1 <= bandwidth_mbps <= 100000:
                        raise ValueError("带宽容量须填写 1 到 100000 Mbps")
                    field = "port_min"
                    port_min = int(values[field])
                    if not 9000 <= port_min <= 25000:
                        raise ValueError
                    field = "port_max"
                    port_max = int(values[field])
                    if not port_min <= port_max <= 25000:
                        raise ValueError
                    field = "client_cidrs"
                    client_cidrs = [item.strip() for item in values[field].split(",") if item.strip()]
                    for cidr in client_cidrs:
                        ipaddress.ip_network(cidr, strict=False)
                except ValueError as error:
                    message = {
                        "capacity": "实例容量须填写整数",
                        "bandwidth_mbps": "带宽容量须填写 1 到 100000 Mbps 的整数",
                        "port_min": "端口起点须填写 9000 至 25000 之间的整数",
                        "port_max": "端口终点须填写起点至 25000 之间的整数",
                        "client_cidrs": "请填写有效的 IP 或 CIDR，多个网段用逗号分隔",
                    }.get(field, str(error))
                    return self.send_admin_page(status=400, enrollment_error=(values, field, message))
                enrollment = secrets.token_urlsafe(32)
                expiry = now_utc() + timedelta(minutes=15)
                with db_lock:
                    db.execute("insert into enrollment_tokens(token_hash,node_id,name,public_ip,api_url,capacity,bandwidth_mbps,port_min,port_max,client_cidrs,expires_at) values(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)",(hashlib.sha256(enrollment.encode()).hexdigest(),node_id,name,public_ip,api_url,capacity,bandwidth_mbps,port_min,port_max,json.dumps(client_cidrs),expiry))
                args = [PUBLIC_URL, enrollment, node_id, name, public_ip, api_url]
                command = f"curl -fsSL {shlex.quote(PUBLIC_URL + '/install-node.sh')} | sudo bash -s -- " + " ".join(shlex.quote(value) for value in args)
                return self.redirect_admin("请在目标节点运行此命令（15 分钟有效，一次性）\n"+command)
            if action == "add_node":
                node_id = form.get("node_id", [""])[0]
                name = form.get("name", [""])[0]
                api_url = form.get("api_url", [""])[0]
                secret = form.get("token", [""])[0]
                public_ip = form.get("public_ip", [""])[0]
                try:
                    public_ip = normalize_public_host(public_ip)
                    existing_node = db.execute("select api_url from nodes where id=%s", (node_id,)).fetchone()
                    if existing_node and existing_node[0] != api_url:
                        raise ValueError("该节点已登记，控制 API 地址不能修改")
                    capacity = max(1, min(10000, int(form.get("capacity", ["100"])[0])))
                    bandwidth_mbps = int(form.get("bandwidth_mbps", ["100"])[0])
                    port_min = int(form.get("port_min", ["9000"])[0])
                    port_max = int(form.get("port_max", ["25000"])[0])
                    if not 1 <= bandwidth_mbps <= 100000 or not valid_node_api_url(api_url) or not (9000 <= port_min <= port_max <= 25000):
                        raise ValueError
                    node = {"id": node_id, "api_url": api_url}
                    previous_secret = NODE_SECRETS.get(node_id)
                    NODE_SECRETS[node_id] = secret
                    save_node_secrets()
                    _, health = node_request(node, "GET", "/v1/health")
                    if health.get("node_id") != node_id:
                        raise RuntimeError("Node ID mismatch")
                    with db_lock:
                        checked_at = now_utc().isoformat(timespec="seconds")
                        active_instances = max(0, int(health.get("active_instances", 0)))
                        db.execute("insert into nodes(id,name,api_url,token_hash,public_ip,public_host,enabled,capacity,bandwidth_mbps,port_min,port_max,last_seen,active_instances,client_cidrs,api_ok,api_checked_at,created_at) values(%s,%s,%s,%s,%s,%s,1,%s,%s,%s,%s,%s,%s,'[]'::jsonb,true,%s,%s) on conflict(id) do update set name=excluded.name,token_hash=excluded.token_hash,public_ip=excluded.public_ip,public_host=excluded.public_host,enabled=1,capacity=excluded.capacity,bandwidth_mbps=excluded.bandwidth_mbps,port_min=excluded.port_min,port_max=excluded.port_max,last_seen=excluded.last_seen,active_instances=excluded.active_instances,api_ok=true,api_checked_at=excluded.api_checked_at", (node_id,name,api_url,hashlib.sha256(secret.encode()).hexdigest(),public_ip,public_ip,capacity,bandwidth_mbps,port_min,port_max,checked_at,active_instances,checked_at,checked_at))
                    return self.redirect_admin(f"节点 {name} 登记成功")
                except (ValueError, RuntimeError, OSError, urllib.error.URLError) as error:
                    if 'previous_secret' in locals() and previous_secret is not None:
                        NODE_SECRETS[node_id] = previous_secret
                    else:
                        NODE_SECRETS.pop(node_id, None)
                    save_node_secrets()
                    return self.send_admin_page(f"节点登记失败：{error}")
            if action == "generate":
                try:
                    count = max(1, min(100, int(form.get("count", ["1"])[0])))
                    days = max(1, min(3650, int(form.get("days", ["30"])[0])))
                    kind = form.get("kind", ["activation"])[0]
                    if kind not in ("activation", "renewal"):
                        raise ValueError
                except ValueError:
                    return self.send_admin_page("请填写有效的卡密用途、数量和天数", 400)
                issued = [(secrets.token_hex(16), generate_card_code(kind, days)) for _ in range(count)]
                created_at = now_utc().isoformat(timespec="seconds")
                with db_lock, db.transaction(), db.cursor() as cursor:
                    cursor.executemany(
                        "insert into licenses(id,code_hash,code_prefix,code_encrypted,days,kind,status,created_at) values(%s,%s,%s,%s,%s,%s,'new',%s)",
                        [(license_id, license_digest(raw), license_prefix(raw), encrypt_card_code(raw), days, kind, created_at)
                         for license_id, raw in issued],
                    )
                return self.redirect_admin(f"卡密已生成（{count} 张，每张仅展示一次）\n" + "\n".join(raw for _, raw in issued))
            return self.send_admin_page()

        if request_path in ("/logout", "/admin/logout", ADMIN_LOGIN_PATH.rstrip("/") + "/logout"):
            token = self.token_from_cookie()
            if not self.csrf_valid(form):
                return self.send_admin_page("安全校验失败，请刷新页面后重试", 403)
            try:
                next_login_path = activate_pending_admin_login_path()
            except OSError:
                logging.exception("Could not activate the pending administrator login path")
                return self.send_admin_page("登录入口切换失败，当前入口仍然有效，请稍后重试", 500)
            with session_lock:
                sessions.pop(token, None)
            return self.send_page("", 303, {
                "Location": next_login_path,
                "Set-Cookie": (
                    f"cluster_session=; Max-Age=0; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/",
                    f"cluster_session=; Max-Age=0; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/admin",
                ),
            })

        if request_path in ("/renew/pay", "/buy"):
            with payment_settings_lock:
                settings = dict(PAYMENT_SETTINGS)
            if not PAYMENT_TEST_MODE and not settings.get("enabled"):
                return self.send_page(page("buy", "在线支付尚未启用，请使用续费卡密或联系管理员", error=True), 503)
            activation_code = form.get("activation_code", [""])[0].strip()
            method = form.get("method", [""])[0].strip().lower()
            if method not in ("alipay", "wxpay"):
                return self.send_page(page("buy", "请选择支付方式", error=True, activation_code=activation_code), 400)
            expired_container = False
            node_for_expired_instance = None
            with db_lock:
                activation = find_license(activation_code, "activation")
                if not activation:
                    renewal_error = "开通卡密无效"
                    target_license_id = ""
                else:
                    target_license_id, _activation_days, activation_status = activation
                    instance = db.execute(
                        """select i.id,i.expires_at,i.status,i.node_id,n.api_url
                           from instances i join nodes n on n.id=i.node_id
                           where i.license_id=%s order by i.created_at desc limit 1""",
                        (target_license_id,),
                    ).fetchone()
                    if activation_status not in ("used", "expired") or not instance:
                        renewal_error = "该开通卡密尚未创建雷达实例"
                    elif instance[2] not in ("active", "paused", "expired"):
                        renewal_error = "该实例当前无法续期，请联系管理员"
                    else:
                        current_expiry = datetime.fromisoformat(instance[1]) if instance[1] else now_utc()
                        if current_expiry.tzinfo is None:
                            current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                        expired_container = instance[2] == "expired" or current_expiry <= now_utc()
                        node_for_expired_instance = {"id": instance[3], "api_url": instance[4]}
                        renewal_error = ""
                    if not renewal_error and instance_has_migration(instance[0]):
                        renewal_error = "该实例正在迁移，请迁移完成后再续期"
            if renewal_error:
                return self.send_page(page("buy", renewal_error, error=True, activation_code=activation_code), 400)
            if expired_container:
                try:
                    node_request(node_for_expired_instance, "GET", f"/v1/instances/{instance[0]}")
                except NodeRequestError as error:
                    if error.status == 404:
                        return self.send_page(page("buy", "原雷达容器已删除，无法保留原地址续期", error=True, activation_code=activation_code), 409)
                    if error.status != 503 or "container is not running" not in str(error):
                        logging.warning("Could not verify expired instance %s before online renewal: %s", instance[0], error)
                        return self.send_page(page("buy", "无法确认原雷达容器状态，请稍后重试", error=True, activation_code=activation_code), 503)
                except (OSError, RuntimeError) as error:
                    logging.warning("Could not verify expired instance %s before online renewal: %s", instance[0], error)
                    return self.send_page(page("buy", "无法连接原雷达节点，请稍后重试", error=True, activation_code=activation_code), 503)
            days = 30
            try:
                base_amount = Decimal(str(settings["renewal_price"])).quantize(Decimal("0.01"))
                fee_amount, amount = calculate_payment_total(
                    base_amount, settings.get("fee_percent", "0"), settings.get("fee_fixed", "0"),
                )
            except (InvalidOperation, ValueError):
                return self.send_page(page("buy", "续期价格或手续费配置无效，请联系管理员", error=True, activation_code=activation_code), 503)
            order_no = secrets.token_hex(16)
            created_at = now_utc()
            if PAYMENT_TEST_MODE:
                try:
                    create_instance_renewal_payment_order(
                        order_no, "test", target_license_id, instance[0], days,
                        base_amount, fee_amount, amount, method, created_at,
                    )
                except ValueError as error:
                    return self.send_page(page("buy", str(error), error=True, activation_code=activation_code), 409)
                except psycopg.Error:
                    logging.exception("Could not create local test payment order %s", order_no)
                    return self.send_page(page("buy", "无法创建本地模拟订单", error=True, activation_code=activation_code), 503)
                self.send_response(303)
                self.send_header("Location", f"/payments/test?order={order_no}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            gateway_request_started = False
            try:
                create_instance_renewal_payment_order(
                    order_no, "epay", target_license_id, instance[0], days,
                    base_amount, fee_amount, amount, method, created_at,
                )
            except ValueError as error:
                return self.send_page(page("buy", str(error), error=True, activation_code=activation_code), 409)
            except psycopg.Error:
                logging.exception("Could not create Epay order %s", order_no)
                return self.send_page(page("buy", "无法创建支付订单，请稍后重试", error=True, activation_code=activation_code), 503)
            try:
                notify_url, return_url = absolute_callback_urls(PUBLIC_URL)
                order = {"order_no": order_no, "kind": "renewal", "kind_label": "雷达在线续期", "days": days, "amount": amount}
                gateway_request_started = True
                gateway_result = create_payment(
                    settings, order, method, self.client_ip(), notify_url, return_url,
                    timeout=int(settings.get("request_timeout_seconds", "30")),
                )
            except PaymentRequestTimedOut as error:
                logging.warning("Epay order %s timed out awaiting gateway response: %s", order_no, error)
                with db_lock:
                    db.execute(
                        "update payment_orders set failure_reason=%s where order_no=%s and status='pending'",
                        ("gateway_timeout", order_no),
                    )
                self.send_response(303)
                self.send_header("Location", f"/payments/return?out_trade_no={order_no}")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            except (RuntimeError, ValueError, OSError, urllib.error.URLError, psycopg.Error) as error:
                logging.exception("Could not create Epay order %s", order_no)
                if not gateway_request_started or isinstance(error, PaymentGatewayRejected):
                    with db_lock:
                        db.execute(
                            "update payment_orders set status='failed',failure_reason=%s where order_no=%s and status='pending'",
                            (str(error)[:250] or "支付网关下单失败", order_no),
                        )
                safe_detail = str(error).strip()[:180]
                message = "支付订单创建失败，请稍后重试" + (f"。原因：{safe_detail}" if safe_detail else "")
                return self.send_page(page("buy", message, error=True, activation_code=activation_code), 502)
            payment_url = gateway_result["payment_url"]
            qr_payload = gateway_result["qr_payload"]
            qr_saved = not qr_payload
            try:
                with db_lock:
                    db.execute(
                        "update payment_orders set payment_url=%s,payment_qr_payload=%s where order_no=%s and status='pending'",
                        (payment_url, qr_payload, order_no),
                    )
                qr_saved = True
            except psycopg.Error:
                logging.exception("Could not persist Epay checkout information for order %s", order_no)
            if qr_payload:
                if qr_saved:
                    payment_url = f"/payments/return?out_trade_no={order_no}"
                else:
                    order.update({"status": "pending"})
                    return self.send_page(payment_order_page(order, qr_svg=qr_svg_data(qr_payload), auto_refresh=False, payment_method=method), 202)
            self.send_response(303)
            self.send_header("Location", payment_url)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return

        admin_renew_path = admin_route_views().get(request_path) == "renewal"
        if request_path == "/renew":
            self.send_response(303)
            self.send_header("Location", "/renew/pay")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if admin_renew_path:
            if not self.csrf_valid(form):
                return self.send_admin_page("安全校验失败，请刷新页面后重试", 403)
            activation_code = form.get("activation_code", [""])[0].strip()
            try:
                days = int(form.get("days", ["0"])[0])
                if not 1 <= days <= 3650:
                    raise ValueError("请输入 1 到 3650 天的续期期限")
                address, expiry, days = extend_instance_by_code(activation_code, days)
                return self.redirect_admin(f"已为 {address} 续期 {days} 天")
            except ValueError as error:
                return self.send_admin_page(str(error), 400)

        if self.path == "/redeem":
            output = []
            requested_node_id = form.get("node_id", [""])[0].strip()
            for code in dict.fromkeys(line.strip() for line in form.get("codes", [""])[0].splitlines() if line.strip()):
                instance = None
                with db_lock:
                    license_row = find_license(code, "activation")
                    if not license_row:
                        output.append(AccessResult("开通卡密无效"))
                        continue
                    license_id, days, state = license_row
                    if state != "new":
                        if state == "used":
                            record = db.execute("select address,expires_at,status from instances where license_id=%s and status in ('active','paused') order by created_at desc limit 1", (license_id,)).fetchone()
                            if record:
                                address, expires_at, instance_status = record
                                output.append(AccessResult("已暂停，请联系管理员恢复" if instance_status == "paused" else "已开通", address if instance_status == "active" else "", expires_at if instance_status == "active" else ""))
                            else:
                                output.append(AccessResult("卡密已使用，当前没有可用实例"))
                            continue
                        if state != "creating":
                            output.append(AccessResult(f"卡密{LICENSE_STATUS.get(state, '状态异常')}"))
                            continue
                        instance = db.execute("select id,node_id from instances where license_id=%s and status='creating' order by created_at desc limit 1", (license_id,)).fetchone()
                        if not instance:
                            # Recover orphaned pre-reservation rows from older controller builds.
                            db.execute("update licenses set status='new' where id=%s and status='creating'", (license_id,))
                            state = "new"
                try:
                    if instance:
                        instance_id, node_id = instance
                        node = next((item for item in node_rows() if item["id"] == node_id), None)
                        if not node:
                            output.append(AccessResult("原节点记录不存在，请联系管理员"))
                            continue
                    else:
                        node = choose_node(self.client_ip(), requested_node_id) if requested_node_id else choose_node(self.client_ip())
                        instance_id = secrets.token_hex(16)
                        created = now_utc()
                        expiry = (created + timedelta(days=days)).isoformat(timespec="seconds")
                        with db_lock, db.transaction():
                            if not locked_node_capacity(db, node["id"]):
                                if requested_node_id:
                                    raise SelectedNodeUnavailable("所选节点暂不可用或容量已满")
                                raise RuntimeError("Selected node has no free capacity")
                            claimed = db.execute("update licenses set status='creating' where id=%s and kind='activation' and status='new'", (license_id,))
                            if claimed.rowcount != 1:
                                output.append(AccessResult("卡密正在处理中，请稍后查询"))
                                continue
                            db.execute("insert into instances(id,license_id,node_id,status,expires_at,created_at) values(%s,%s,%s,'creating',%s,%s)", (instance_id,license_id,node["id"],expiry,created.isoformat(timespec="seconds")))
                    result = provision_instance(node, instance_id, license_id, days)
                    output.append(result or AccessResult("开通处理中，请稍后用同一卡密查询"))
                except SelectedNodeUnavailable as error:
                    output.append(AccessResult(str(error) + "，请刷新后重试"))
                except (RuntimeError, OSError, urllib.error.URLError, KeyError):
                    logging.exception("Cluster redemption could not be confirmed")
                    output.append(AccessResult("状态待确认，请稍后用同一卡密重试"))
            if not output:
                return self.send_page(page("redeem", "请输入开通卡密", error=True), 400)
            return self.redirect_result("redeem", output)
        self.send_page("Not found", 404)

    def redirect_result(self, mode, results):
        token = secrets.token_urlsafe(24)
        REDEEM_RESULTS[token] = (mode, results)
        self.send_response(303)
        self.send_header("Location", f"/redeem-result/{token}")
        self.end_headers()

    def redirect_admin(self, message):
        token = self.token_from_cookie()
        if not token:
            token = secrets.token_urlsafe(32)
            csrf_token = secrets.token_urlsafe(32)
            with session_lock:
                sessions[token] = csrf_token
        ADMIN_NOTICES[token] = message
        self.send_response(303)
        self.send_header("Location", getattr(self, "admin_return_path", "/admin"))
        self.send_header("Set-Cookie", f"cluster_session={token}; HttpOnly{COOKIE_SECURE}; SameSite=Lax; Path=/; Max-Age=28800")
        self.end_headers()


if __name__ == "__main__":
    threading.Thread(target=expire_instances, daemon=True).start()
    threading.Thread(target=node_probe_loop, daemon=True).start()
    threading.Thread(target=traffic_loop, daemon=True).start()
    threading.Thread(target=job_retry_loop, daemon=True).start()
    threading.Thread(target=provision_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
