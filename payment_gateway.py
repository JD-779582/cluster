"""Epay v1/v2 protocol helpers used by the cluster card checkout."""
import base64
import hashlib
import hmac
import http.client
import io
import json
import os
import tempfile
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import qrcode
from qrcode.image.svg import SvgPathImage


DEFAULT_SETTINGS = {
    "enabled": False,
    "gateway_url": "",
    "merchant_id": "",
    "epay_version": "v1",
    "merchant_key": "",
    "private_key": "",
    "platform_public_key": "",
    "activation_price": "45.00",
    "renewal_price": "45.00",
    "fee_percent": "0.00",
    "fee_fixed": "0.00",
    "request_timeout_seconds": "30",
}


class PaymentGatewayRejected(RuntimeError):
    """The gateway explicitly declined an order request."""


class PaymentRequestTimedOut(RuntimeError):
    """The gateway may have created an order, but its response did not arrive."""


def load_settings(path):
    try:
        with open(path, encoding="utf-8") as settings_file:
            stored = json.load(settings_file)
    except FileNotFoundError:
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    return {**DEFAULT_SETTINGS, **stored}


def save_settings(path, settings):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(prefix=".payment-settings-", dir=directory)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as settings_file:
            json.dump(settings, settings_file, ensure_ascii=False, indent=2)
            settings_file.write("\n")
            settings_file.flush()
            os.fsync(settings_file.fileno())
        os.replace(temporary_path, path)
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


def validate_settings(settings):
    gateway_url = str(settings.get("gateway_url", "")).strip().rstrip("/")
    parsed = urlsplit(gateway_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("易支付网关地址须为有效的 HTTP 或 HTTPS 地址")
    merchant_id = str(settings.get("merchant_id", "")).strip()
    if not merchant_id or len(merchant_id) > 128:
        raise ValueError("请填写有效的易支付商户号")
    version = str(settings.get("epay_version", "v1")).strip().lower()
    if version not in ("v1", "v2"):
        raise ValueError("易支付接口版本只能选择 v1 或 v2")
    if version == "v1" and not str(settings.get("merchant_key", "")).strip():
        raise ValueError("易支付 v1 需要商户密钥")
    if version == "v2":
        if not str(settings.get("private_key", "")).strip():
            raise ValueError("易支付 v2 需要商户私钥")
        if not str(settings.get("platform_public_key", "")).strip():
            raise ValueError("易支付 v2 需要平台公钥")
        _load_private_key(settings["private_key"])
        _load_public_key(settings["platform_public_key"])
    for field in ("activation_price", "renewal_price"):
        try:
            amount = float(settings.get(field, ""))
        except (TypeError, ValueError) as error:
            raise ValueError("套餐价格须为大于 0 且不超过 100000 的金额") from error
        if not 0 < amount <= 100000:
            raise ValueError("套餐价格须为大于 0 且不超过 100000 的金额")
    try:
        fee_percent = Decimal(str(settings.get("fee_percent", "0")))
        fee_fixed = Decimal(str(settings.get("fee_fixed", "0")))
    except InvalidOperation as error:
        raise ValueError("手续费比例须为 0–100%，固定手续费须为 0–100000 元") from error
    if not fee_percent.is_finite() or not Decimal("0") <= fee_percent <= Decimal("100"):
        raise ValueError("手续费比例须为 0–100%")
    if not fee_fixed.is_finite() or not Decimal("0") <= fee_fixed <= Decimal("100000"):
        raise ValueError("固定手续费须为 0–100000 元")
    try:
        request_timeout = int(settings.get("request_timeout_seconds", "30"))
    except (TypeError, ValueError) as error:
        raise ValueError("易支付请求超时须为 5–120 秒") from error
    if not 5 <= request_timeout <= 120:
        raise ValueError("易支付请求超时须为 5–120 秒")
    return {
        **settings,
        "enabled": bool(settings.get("enabled")),
        "gateway_url": gateway_url,
        "merchant_id": merchant_id,
        "epay_version": version,
        "fee_percent": f"{fee_percent:.2f}",
        "fee_fixed": f"{fee_fixed:.2f}",
        "request_timeout_seconds": str(request_timeout),
    }


def calculate_payment_total(base_amount, fee_percent="0", fee_fixed="0"):
    base = Decimal(str(base_amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    percent = Decimal(str(fee_percent))
    fixed = Decimal(str(fee_fixed))
    fee = (base * percent / Decimal("100") + fixed).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return fee, base + fee


def public_settings(settings):
    return {
        **{key: settings.get(key, DEFAULT_SETTINGS[key]) for key in DEFAULT_SETTINGS if key not in ("merchant_key", "private_key", "platform_public_key")},
        "has_merchant_key": bool(settings.get("merchant_key")),
        "has_private_key": bool(settings.get("private_key")),
        "has_platform_public_key": bool(settings.get("platform_public_key")),
    }


def sign_content(parameters):
    return "&".join(
        f"{key}={parameters[key]}"
        for key in sorted(parameters)
        if key not in ("sign", "sign_type") and parameters[key] not in (None, "")
    )


def sign_v1(parameters, merchant_key):
    return hashlib.md5((sign_content(parameters) + merchant_key).encode()).hexdigest()


def verify_v1(parameters, merchant_key):
    supplied = str(parameters.get("sign", "")).strip().lower()
    if not supplied or str(parameters.get("sign_type", "MD5")).upper() != "MD5":
        return False
    return hmac.compare_digest(sign_v1(parameters, merchant_key), supplied)


def _load_private_key(value):
    pem = value.replace("\\n", "\n").encode()
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("易支付 v2 商户私钥必须是 RSA PEM")
    return key


def _load_public_key(value):
    pem = value.replace("\\n", "\n").encode()
    try:
        key = serialization.load_pem_public_key(pem)
    except ValueError:
        key = serialization.load_pem_public_key(b"-----BEGIN PUBLIC KEY-----\n" + pem + b"\n-----END PUBLIC KEY-----")
    if not isinstance(key, rsa.RSAPublicKey):
        raise ValueError("易支付 v2 平台公钥必须是 RSA PEM")
    return key


def sign_v2(parameters, private_key):
    signature = _load_private_key(private_key).sign(
        sign_content(parameters).encode(), padding.PKCS1v15(), hashes.SHA256(),
    )
    return base64.b64encode(signature).decode()


def verify_v2(parameters, public_key):
    try:
        _load_public_key(public_key).verify(
            base64.b64decode(str(parameters.get("sign", "")), validate=True),
            sign_content(parameters).encode(), padding.PKCS1v15(), hashes.SHA256(),
        )
        return str(parameters.get("sign_type", "RSA")).upper() == "RSA"
    except (ValueError, TypeError):
        return False
    except Exception:
        return False


def create_payment(settings, order, method, client_ip, notify_url, return_url, timeout=15):
    if not settings.get("enabled"):
        raise ValueError("在线支付尚未启用")
    version = settings["epay_version"]
    parameters = {
        "pid": settings["merchant_id"],
        "type": method,
        "out_trade_no": order["order_no"],
        "notify_url": notify_url,
        "return_url": return_url,
        "name": f"云汐雷达 {order['kind_label']} {order['days']}天",
        "money": f"{float(order['amount']):.2f}",
        "clientip": client_ip,
    }
    endpoint = settings["gateway_url"] + ("/mapi.php" if version == "v1" else "/api/pay/create")
    if version == "v1":
        parameters["device"] = "pc"
        parameters["sign"] = sign_v1(parameters, settings["merchant_key"])
        parameters["sign_type"] = "MD5"
    else:
        parameters["method"] = "web"
        parameters["timestamp"] = str(int(time.time()))
        parameters["sign"] = sign_v2(parameters, settings["private_key"])
        parameters["sign_type"] = "RSA"
    request = Request(
        endpoint,
        data=urlencode(parameters).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json", "Accept-Encoding": "identity"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
            for _ in range(2):
                if not isinstance(payload, str):
                    break
                payload = json.loads(payload)
    except HTTPError as error:
        detail = ""
        try:
            response_text = error.read(4096).decode("utf-8", errors="replace")
            response_payload = json.loads(response_text)
            if isinstance(response_payload, dict) and response_payload.get("msg"):
                detail = f"：{str(response_payload['msg'])[:120]}"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        error_type = PaymentGatewayRejected if 400 <= error.code < 500 else RuntimeError
        raise error_type(f"易支付网关返回 HTTP {error.code}{detail}") from error
    except (TimeoutError, http.client.HTTPException) as error:
        if isinstance(error, TimeoutError):
            raise PaymentRequestTimedOut("易支付响应超时，订单状态待确认") from error
        raise RuntimeError(f"易支付 HTTP 协议异常：{str(error)[:120]}") from error
    except URLError as error:
        reason = str(getattr(error, "reason", "连接失败"))[:120]
        raise RuntimeError(f"无法连接易支付网关：{reason}") from error
    except OSError as error:
        raise RuntimeError(f"易支付请求异常：{str(error)[:120]}") from error
    except UnicodeDecodeError as error:
        raise RuntimeError("易支付响应不是 UTF-8 文本") from error
    except json.JSONDecodeError as error:
        raise RuntimeError("易支付响应不是有效 JSON") from error
    expected_code = 1 if version == "v1" else 0
    if not isinstance(payload, dict) or payload.get("code") != expected_code:
        message = payload.get("msg") if isinstance(payload, dict) else ""
        raise PaymentGatewayRejected("易支付未创建订单" + (f"：{str(message)[:160]}" if message else ""))
    qr_payload = ""
    payment_url = ""
    if version == "v2" and str(payload.get("pay_type", "")).lower() == "qrcode":
        qr_payload = str(payload.get("pay_info") or "").strip()
    else:
        payment_url = str(payload.get("payurl") or payload.get("urlscheme") or payload.get("pay_info") or "").strip()
        if version == "v1" and not payment_url:
            qr_payload = str(payload.get("qrcode") or "").strip()
    if not payment_url and not qr_payload:
        raise RuntimeError("易支付响应中没有可用的付款地址")
    parsed_payment = urlsplit(payment_url) if payment_url else None
    if payment_url and (parsed_payment.scheme not in ("http", "https") or not parsed_payment.netloc):
        raise RuntimeError("易支付返回了无效的付款地址")
    if qr_payload and (len(qr_payload) > 4096 or any(ord(character) < 32 for character in qr_payload)):
        raise RuntimeError("易支付返回了无效的二维码内容")
    return {
        "payment_url": payment_url,
        "qr_payload": qr_payload,
        "trade_no": str(payload.get("trade_no") or ""),
    }


def callback_parameters(form):
    return {key: values[0] for key, values in form.items() if values}


def verify_callback(settings, parameters):
    if parameters.get("pid", "").strip() != settings.get("merchant_id", "").strip():
        return False
    if settings.get("epay_version") == "v2":
        return verify_v2(parameters, settings.get("platform_public_key", ""))
    return verify_v1(parameters, settings.get("merchant_key", ""))


def absolute_callback_urls(public_url):
    base = public_url.rstrip("/")
    return base + "/payments/epay/notify", base + "/payments/return"


def qr_svg_data(payload):
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=3)
    qr.add_data(payload)
    qr.make(fit=True)
    image = qr.make_image(image_factory=SvgPathImage)
    output = io.BytesIO()
    image.save(output)
    return base64.b64encode(output.getvalue()).decode("ascii")
