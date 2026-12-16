"""HTML for the NexoRadar administration and customer pages."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
import math
from pathlib import Path


STYLE = Path(__file__).with_name("console.css").read_text(encoding="utf-8")
LICENSE_STATUS = {
    "new": "未使用",
    "used": "已使用",
    "creating": "开通中",
    "expired": "已过期",
    "revoked": "已撤销",
}
DISPLAY_ZONE = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class AccessResult:
    status: str
    address: str = ""
    expires_at: str = ""


def display_time(value):
    if not value:
        return "—"
    return datetime.fromisoformat(value).astimezone(DISPLAY_ZONE).strftime("%Y-%m-%d %H:%M:%S")


def document(title, body):
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="referrer" content="no-referrer">
  <title>{title} · NexoRadar</title>
  <style>{STYLE}</style>
</head>
<body>
{body}
{SCRIPT}
</body>
</html>"""


BRAND = """<div class="brand"><span class="brand-mark" aria-hidden="true"></span><span>NexoRadar</span></div>"""


def notice(message, error=False):
    if not message:
        return ""
    title, _, detail = message.partition("\n")
    extra = f'<pre id="operation-output">{escape(detail)}</pre><button type="button" class="secondary copy" data-copy="operation-output">复制</button>' if detail else ""
    role = "alert" if error else "status"
    return f'<section class="notice {role}" role="{role}"><strong>{escape(title)}</strong>{extra}</section>'


def result_cards(results):
    cards = []
    addresses = []
    for number, result in enumerate(results, 1):
        label = f"第 {number} 张 · " if len(results) > 1 else ""
        if not result.address:
            cards.append(f'<li class="result failed"><p>{label}{escape(result.status)}</p></li>')
            continue
        host, _, port = result.address.rpartition(":")
        address = result.address
        if ":" in host and not host.startswith("["):
            address = f"[{host}]:{port}"
        addresses.append(address)
        cards.append(f"""<li class="result connected">
          <p class="state good">{label}{escape(result.status)}</p>
          <div class="connection">
            <div><span class="muted">雷达地址</span><strong class="mono" id="address-{number}">{escape(address)}</strong></div>
            <button type="button" class="secondary copy" data-copy="address-{number}">复制地址</button>
          </div>
          <dl class="connection-details">
            <div><dt>服务器地址</dt><dd><span class="mono" id="host-{number}">{escape(host.strip("[]"))}</span> <button type="button" class="secondary copy" data-copy="host-{number}" aria-label="复制服务器地址">复制</button></dd></div>
            <div><dt>端口</dt><dd><span class="mono" id="port-{number}">{escape(port)}</span> <button type="button" class="secondary copy" data-copy="port-{number}" aria-label="复制端口">复制</button></dd></div>
            <div><dt>到期时间（UTC+8）</dt><dd>{escape(display_time(result.expires_at))}</dd></div>
          </dl>
        </li>""")
    if not cards:
        return ""
    all_addresses = escape("\n".join(addresses), quote=True)
    copy_all = f'<button type="button" class="secondary copy" data-copy-text="{all_addresses}">复制全部雷达地址</button>' if len(addresses) > 1 else ""
    return f'<ol class="results" aria-label="处理结果">{"".join(cards)}</ol>{copy_all}'


def rate_label(value):
    if value is None:
        return "采样中"
    rate = max(0, float(value))
    units = ("B/s", "KiB/s", "MiB/s", "GiB/s")
    unit = 0
    while rate >= 1024 and unit < len(units) - 1:
        rate /= 1024
        unit += 1
    return f"{rate:.1f} {units[unit]}" if unit else f"{rate:.0f} {units[unit]}"


def bandwidth_percent(node):
    value = node.get("bandwidth_percent")
    if value is None:
        upload = node.get("upload_bytes_per_second")
        download = node.get("download_bytes_per_second")
        capacity = node.get("bandwidth_mbps")
        if upload is None or download is None or not capacity:
            return None
        value = max(float(upload), float(download)) * 8 / (float(capacity) * 1_000_000) * 100
    try:
        percentage = float(value)
    except (TypeError, ValueError):
        return None
    return percentage if math.isfinite(percentage) and percentage >= 0 else None


def customer_node_name(value, position):
    name = str(value or "").strip()
    if not name or any(character in name for character in ".:/\\"):
        return f"节点 {position + 1}"
    return name


def node_load_label(percentage):
    if percentage is None:
        return "采样中", "pending"
    if percentage >= 80:
        return "繁忙", "busy"
    if percentage >= 50:
        return "一般", "normal"
    return "空闲", "idle"


def node_recommendation_load(node):
    percentage = bandwidth_percent(node)
    memory = node.get("memory_usage")
    if percentage is None or memory is None:
        return math.inf
    try:
        memory = float(memory)
    except (TypeError, ValueError):
        return math.inf
    return max(percentage, memory) if math.isfinite(memory) else math.inf


def redeem_node_picker(nodes):
    ordered_nodes = sorted(
        nodes,
        key=node_recommendation_load,
    )
    recommended_id = next(
        (node["id"] for node in ordered_nodes
         if node_recommendation_load(node) < 80 and not node.get("bandwidth_overloaded")),
        None,
    )
    options = []
    for position, node in enumerate(ordered_nodes):
        node_id = escape(str(node["id"]), quote=True)
        name = escape(customer_node_name(node.get("name"), position))
        active = int(node["active_instances"])
        capacity = int(node["capacity"])
        upload = escape(rate_label(node.get("upload_bytes_per_second")))
        download = escape(rate_label(node.get("download_bytes_per_second")))
        percentage = bandwidth_percent(node)
        percent_label = "采样中" if percentage is None else f"{percentage:.1f}%"
        percent_width = 0 if percentage is None else min(100, percentage)
        capacity_label = "—" if not node.get("bandwidth_mbps") else f"{float(node['bandwidth_mbps']):g} Mbps"
        memory = node.get("memory_usage")
        memory_label = "采样中" if memory is None else f"{float(memory):.0f}%"
        state_label, state_class = node_load_label(percentage)
        overloaded = bool(node.get("bandwidth_overloaded"))
        if overloaded:
            state_label, state_class = "超载", "busy"
            percent_label = "100%+"
        recommendation = '<span class="node-badge recommended">推荐</span>' if node["id"] == recommended_id else ""
        percent_data = "" if percentage is None else f"{percentage:.1f}"
        memory_data = "" if memory is None else f"{float(memory):.1f}"
        options.append(f"""<label class="node-option" data-node-id="{node_id}" data-bandwidth-percent="{percent_data}" data-bandwidth-overloaded="{str(overloaded).lower()}" data-memory-usage="{memory_data}" data-bandwidth-limit="{escape(capacity_label, quote=True)}" data-upload-rate="{upload}" data-download-rate="{download}" data-active="{active}" data-capacity="{capacity}" data-load-state="{state_class}" data-load-label="{state_label}">
          <input type="radio" name="node_id" value="{node_id}">
          <span class="node-option-content">
          <span class="node-card-header"><strong>{name}</strong><span class="node-badges">{recommendation}<span class="node-badge {state_class}">{state_label}</span></span></span>
            <span class="bandwidth-track" role="progressbar" aria-label="带宽占用" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percent_width:.1f}"><span class="bandwidth-fill {state_class}" style="width:{percent_width:.1f}%"></span></span>
            <span class="node-meter-values"><span>带宽 <strong>{percent_label}</strong> <small>/ {capacity_label}</small></span><span>内存 <strong>{memory_label}</strong></span></span>
            <span class="node-card-footer"><span>↑ {upload} <span class="muted">·</span> ↓ {download}</span><span>实例 {active} / {capacity}</span></span>
          </span>
        </label>""")
    availability = "" if nodes else '<p class="node-empty" data-node-empty>暂时没有在线且有容量的节点</p>'
    return f"""<section class="node-picker" role="group" aria-labelledby="redeem-node-heading">
      <h2 class="node-picker-title" id="redeem-node-heading">选择雷达节点</h2>
      <div class="node-picker-heading"><p class="helper">按资源负载排序，推荐较空闲的节点</p><button type="button" class="secondary node-refresh" id="refresh-redeem-nodes">刷新资源</button></div>
      <div class="node-options" id="redeem-node-list" aria-live="polite">
        <label class="node-option node-auto"><input type="radio" name="node_id" value="" checked>
          <span class="node-option-content"><span class="node-card-header"><strong>自动选择</strong><span class="node-badge auto">自动</span></span><small class="node-auto-help">根据访问网络和节点负载分配</small></span>
        </label>
        {"".join(options)}{availability}
      </div>
      <div class="node-summary" id="node-summary" aria-live="polite">
        <div class="node-card-header"><strong id="node-summary-name">自动选择</strong><span class="node-badge auto" id="node-summary-status">自动</span></div>
        <div class="bandwidth-track" role="progressbar" aria-label="当前选择的带宽占用" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><span class="bandwidth-fill idle" id="node-summary-fill" style="width:0%"></span></div>
        <div class="node-meter-values"><span>带宽 <strong id="node-summary-percent">自动</strong> <small id="node-summary-limit"></small></span><span>内存 <strong id="node-summary-memory">—</strong></span></div>
        <div class="node-card-footer"><span id="node-summary-rates">根据访问网络和节点负载分配</span><span id="node-summary-instances"></span></div>
      </div>
      <div class="node-legend" aria-label="带宽负载说明"><span><i></i>空闲 &lt; 50%</span><span class="normal"><i></i>一般 50–80%</span><span class="busy"><i></i>繁忙 ≥ 80%</span></div>
      <small class="node-refresh-status" id="node-refresh-status">带宽信息每 15 秒刷新</small>
    </section>"""


def customer_page(mode, message, results, error, node_options=()):
    if mode == "login":
        title = "登录集群控制台"
        body = f"""
        <h1>{title}</h1>
        {notice(message, error=True)}
        <form class="form-stack" method='post' action='/admin'>
          <label>管理员密码<input name="password" type="password" autocomplete="current-password" required></label>
          <button>登录</button>
        </form>"""
    else:
        renewing = mode == "renew"
        title = "续期雷达" if renewing else "开通雷达"
        route = "/renew" if renewing else "/redeem"
        if renewing:
            fields = renewal_fields()
        else:
            fields = f"""
          <div class="redeem-layout">
            {redeem_node_picker(node_options)}
            <section class="redeem-code-panel" aria-labelledby="redeem-code-heading">
              <h2 id="redeem-code-heading">开通卡密</h2>
              <p class="helper" id="code-help">可一次提交多张卡密，每行一张</p>
              <label for="redeem-codes">卡密</label>
              <textarea id="redeem-codes" name="codes" rows="5" autocomplete="off" spellcheck="false" placeholder="粘贴卡密，每行一张" required aria-describedby="code-help"></textarea>
              <button>验证并开通</button>
            </section>
          </div>"""
        active = 'aria-current="page"'
        body = f"""
        <nav class="customer-nav" aria-label="雷达接入">
          <a href="/" {active if not renewing else ""}>开通</a>
          <a href="/renew" {active if renewing else ""}>续期</a>
        </nav>
        <header class="customer-intro"><p class="eyebrow">节点服务</p><h1>{title}</h1><p class="customer-lede">{"使用续期卡密延长现有雷达服务" if renewing else "选择可用节点，提交卡密后获取雷达连接地址"}</p></header>
        {notice(message, error)}
        {result_cards(results)}
        <form class="form-stack{' renewal-form' if renewing else ' redeem-form'}" method='post' action='{route}'>
          {fields}
          {('<button>确认续期</button>' if renewing else '')}
        </form>"""
    shell_class = "login-shell" if mode == "login" else "customer-shell"
    return document(title, f"""<main class="{shell_class}">
      <div class="customer-header">{BRAND}</div>
      <section class="customer-card{' login-card' if mode == 'login' else ''}">{body}</section>
    </main>""")


def renewal_fields():
    return """
    <label>原开通卡密<input name="activation_code" autocomplete="off" spellcheck="false" required></label>
    <label>续期卡密<input name="renewal_code" autocomplete="off" spellcheck="false" required></label>"""


def table(title, headings, rows, empty, table_class=""):
    headers = "".join(f'<th scope="col">{heading}</th>' for heading in headings)
    if not rows:
        rows = [f'<tr data-empty><td class="empty" colspan="{len(headings)}">{empty}</td></tr>']
    return f"""<div class="table-wrap" tabindex="0" role="region" aria-label="{title}">
      <table class="{table_class}"><thead><tr>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""


def admin_page(nodes, node_counts, licenses, license_counts, is_healthy, csrf_token, message, error, enrollment_error=None, migrations=()):
    csrf = f"<input type='hidden' name='csrf_token' value='{escape(csrf_token, quote=True)}'>"
    values, invalid_field, error_message = enrollment_error or ({}, "", "")

    def enrollment_input(key, attributes="", default=""):
        value = escape(values.get(key, default), quote=True)
        invalid = ' aria-invalid="true" aria-describedby="enroll-error" autofocus' if key == invalid_field else ""
        return f'<input name="{key}" value="{value}" {attributes}{invalid}>'

    enrollment_notice = f'<p class="notice alert" role="alert" id="enroll-error">{escape(error_message)}</p>' if error_message else ""
    online = 0
    occupied = 0
    capacity = 0
    node_rows = []
    for node in nodes:
        healthy = is_healthy(node)
        online += healthy
        count = max(node["active_instances"], node_counts.get(node["id"], 0))
        occupied += count
        capacity += node["capacity"]
        if node.get("state") == "disabled" or not node["enabled"]:
            state, tone = "已停用", "neutral"
        elif node.get("state") == "maintenance":
            state, tone = "维护中", "warn"
        elif node.get("state") == "draining":
            state, tone = "排空中", "warn"
        elif node.get("state") == "offline":
            state, tone = "离线", "bad"
        elif healthy:
            state, tone = "在线", "good"
        elif not node["last_seen"]:
            state, tone = "等待心跳", "warn"
        elif not node["api_ok"]:
            state, tone = "控制 API 不可达", "bad"
        elif max(node.get("memory_usage", 0), node.get("disk_usage", 0)) >= 95:
            state, tone = "资源不足", "warn"
        else:
            state, tone = "离线", "bad"
        host = escape(node.get("public_host") or node["public_ip"], quote=True)
        mode = node.get("state", "online") if node["enabled"] else "disabled"
        modes = {
            "online": "参与调度", "maintenance": "维护中", "draining": "排空中",
            "offline": "手动下线", "disabled": "禁用",
        }
        mode_options = "".join(
            f'<option value="{value}"{" selected" if value == mode else ""}>{label}</option>'
            for value, label in modes.items()
        )
        node_rows.append(f"""<article class="node-record">
          <header class="node-record-heading"><div><h3>{escape(node['name'])}</h3><span class="mono">{escape(node['id'])}</span></div><span class="state {tone}">{state}</span></header>
          <dl class="node-record-metrics">
            <div><dt>实例 / 容量</dt><dd>{count} / {node['capacity']}</dd></div>
            <div><dt>CPU</dt><dd>{float(node.get('cpu_usage', 0)):.1f}%</dd></div>
            <div><dt>内存</dt><dd>{float(node.get('memory_usage', 0)):.1f}%</dd></div>
            <div><dt>磁盘</dt><dd>{float(node.get('disk_usage', 0)):.1f}%</dd></div>
          </dl>
          <div class="node-record-controls">
          <form class="node-host-form" method='post' action='/admin'>{csrf}
            <input type="hidden" name="action" value="set_node_host">
            <input type="hidden" name="node_id" value="{escape(node['id'])}">
            <label>客户连接地址<input class="mono" name="public_host" aria-label="客户连接地址" value="{host}" maxlength="253" required></label>
            <button class="secondary">保存地址</button>
          </form>
          <form class="node-bandwidth-form" method='post' action='/admin'>{csrf}
            <input type="hidden" name="action" value="set_node_bandwidth">
            <input type="hidden" name="node_id" value="{escape(node['id'])}">
            <label>带宽上限
              <span class="node-bandwidth-input"><input type="number" name="bandwidth_mbps" min="1" max="100000" value="{int(node.get('bandwidth_mbps', 100))}" aria-label="节点带宽上限 Mbps" required><span>Mbps</span></span>
            </label>
            <button class="secondary">保存</button>
          </form>
          <div class="node-api"><span>控制 API</span><code class="mono">{escape(node['api_url'])}</code></div>
          <form class="node-state-form" method='post' action='/admin'>{csrf}
            <input type="hidden" name="action" value="set_node_state">
            <input type="hidden" name="node_id" value="{escape(node['id'])}">
            <label>调度状态<select name="state" aria-label="调度状态">{mode_options}</select></label><button class="secondary">更新状态</button>
          </form>
          </div>
        </article>""")

    license_rows = []
    for license_id, prefix, days, kind, state, node_id, address, expires, traffic_rx, traffic_tx, instance_id, container_name, instance_state in licenses:
        action = "—"
        if kind == "activation" and state in ("used", "expired") and node_id:
            action = f"""<form method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="extend_instance">
              <input type="hidden" name="license_id" value="{escape(license_id)}">
              <input type="number" name="days" min="1" max="3650" value="30" aria-label="续期天数" required>
              <button class="secondary">续期</button>
            </form>"""
            options = "".join(f'<option value="{escape(item["id"])}">{escape(item["name"])}</option>' for item in nodes if item["id"] != node_id and is_healthy(item))
            if state == "used" and instance_state == "active":
                action += f"""<form method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="set_instance_state">
              <input type="hidden" name="license_id" value="{escape(license_id)}">
              <input type="hidden" name="paused" value="1">
              <button class="secondary" data-confirm="暂停后容器将停止运行，租期继续计算。确认暂停？">暂停</button>
            </form>"""
            elif state == "used" and instance_state == "paused":
                action += f"""<form method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="set_instance_state">
              <input type="hidden" name="license_id" value="{escape(license_id)}">
              <input type="hidden" name="paused" value="0">
              <button class="secondary">恢复</button>
            </form>"""
            if state == "used" and instance_state == "active" and options:
                action += f"""<form method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="migrate_instance">
              <input type="hidden" name="license_id" value="{escape(license_id)}">
              <input type="hidden" name="source_node_id" value="{escape(node_id)}">
              <select name="target_node_id" aria-label="目标节点">{options}</select>
              <button class="secondary" data-confirm="迁移完成后客户需要使用新的域名和端口。提交迁移？">更换节点</button>
            </form>"""
        action += f"""<form method='post' action='/admin'>{csrf}
          <input type="hidden" name="action" value="delete_license">
          <input type="hidden" name="license_id" value="{escape(license_id)}">
          <button class="danger" data-confirm="删除卡密及其关联的雷达实例？此操作无法撤销。">删除</button>
        </form>"""
        display_state = "paused" if kind == "activation" and state == "used" and instance_state == "paused" else state
        tone = {"new": "neutral", "used": "good", "creating": "warn", "paused": "warn"}.get(display_state, "bad")
        traffic = (
            f'<span data-instance-traffic="{escape(instance_id)}">等待采样</span>'
            f'<small>累计 ↑ {traffic_tx} B · ↓ {traffic_rx} B</small>'
            if instance_id and state == "used" and instance_state == "active" else "—"
        )
        license_rows.append(f"""<tr data-status="{escape(state)}">
          <td data-label="选择"><input type="checkbox" name="license_ids" value="{escape(license_id)}" form="delete-selected" aria-label="选择此卡密"></td>
          <th scope="row" class="mono" data-label="卡密">{escape(prefix)}…</th>
          <td data-label="用途">{'续期' if kind == 'renewal' else '开通'}</td><td data-label="期限">{days} 天</td>
          <td data-label="状态"><span class="state {tone}">{'已暂停' if display_state == 'paused' else escape(LICENSE_STATUS.get(state, state))}</span></td>
          <td data-label="节点 / 容器">{escape(node_id or '—')}<small class="mono">{escape(container_name or '')}</small>{f'<small class="state {tone}">{"已暂停" if display_state == "paused" else "运行中" if instance_state == "active" else ""}</small>' if instance_state in ("active", "paused") else ''}</td><td class="mono" data-label="连接地址">{escape(address or '—')}</td>
          <td data-label="到期时间（UTC+8）">{escape(display_time(expires))}</td><td class="mono" data-label="流量">{traffic}</td><td data-label="操作">{action}</td>
        </tr>""")

    node_contents = "".join(node_rows) or '<p class="empty panel">尚未接入雷达节点</p>'
    nodes_table = f'<div class="node-record-list">{node_contents}</div>'
    license_headings = ["选择", "卡密", "用途", "期限", "状态", "节点 / 容器", "连接地址", "到期时间（UTC+8）", "流量", "操作"]
    for column in (1, 3, 4, 5, 6, 7):
        license_headings[column] = f'<button class="secondary" type="button" data-sort="{column}">{license_headings[column]}</button>'
    licenses_table = table("卡密与实例", license_headings, license_rows, "暂无卡密记录", "license-table")
    migrations_table = migration_table(migrations, csrf)
    status_options = "".join(f'<option value="{state}">{label}</option>' for state, label in LICENSE_STATUS.items())
    return document("集群控制台", f"""
    <div class="console">
      <aside class="sidebar">
        {BRAND}
        <nav aria-label="控制台导航">
          <a href="#overview" aria-current="location">运行总览</a>
          <a href="#nodes">雷达节点</a>
          <a href="#enroll">接入节点</a>
          <a href="#issue-codes">生成卡密</a>
          <a href="#licenses">卡密与实例</a>
          <a href="#migrations">迁移任务</a>
          <a href="#renewal">续期实例</a>
          <a href="#security">账户安全</a>
        </nav>
      </aside>
      <div class="workspace">
        <header class="topbar">
          <span>集群控制台</span>
          <a class="secondary button" href="#security">修改密码</a>
          <form method='post' action='/admin/logout'>{csrf}<button class="secondary">退出登录</button></form>
        </header>
        <main class="workspace-body">
          <section id="overview" class="overview">
            <div class="heading"><div><p class="eyebrow">集群运行</p><h1>运行概览</h1></div><a class="secondary button" href="/admin">刷新数据</a></div>
            {notice(message, error)}
            <div class="overview-data">
              <div class="topology">
                <div class="topology-end"><span class="topology-mark" aria-hidden="true"></span><span>中央控制器</span></div>
                <span class="topology-line" aria-hidden="true"></span>
                <div class="topology-end"><strong>{online} <small>/ {len(nodes)}</small></strong><span>节点在线</span></div>
              </div>
              <dl class="metrics">
                <div><dt>实例 / 登记容量</dt><dd>{occupied} <small>/ {capacity}</small></dd></div>
                <div><dt>卡密 · 已使用</dt><dd>{license_counts.get('used', 0)}</dd></div>
                <div><dt>卡密 · 未使用</dt><dd>{license_counts.get('new', 0)}</dd></div>
              </dl>
            </div>
          </section>
          <section id="nodes" class="section">
            <div class="heading"><h2>雷达节点</h2><a href="#enroll">接入节点 ↓</a></div>
            {nodes_table}
          </section>
          <section id="enroll" class="section">
            <div class="heading"><h2>接入节点</h2></div>
            <form class="panel" method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="enroll">
              {enrollment_notice}
              <div class="form-grid">
                <label>节点 ID{enrollment_input('node_id', 'required pattern="[A-Za-z0-9_&#92;-]+"')}</label>
                <label>节点名称{enrollment_input('name', 'required')}</label>
                <label>节点域名或公网地址{enrollment_input('public_ip', 'placeholder="例如 hk1.ld.852079.xyz" required')}</label>
                <label>控制 API 地址{enrollment_input('api_url', 'type="url" placeholder="http://10.8.0.2:8081 或 https://hk1-api.example.com" required')}</label>
                <label>实例容量{enrollment_input('capacity', 'type="number" min="1" max="10000"', '100')}</label>
                <label>带宽上限（Mbps）{enrollment_input('bandwidth_mbps', 'type="number" min="1" max="100000" required', '100')}</label>
                <label>端口起点{enrollment_input('port_min', 'type="number" min="9000" max="25000"', '9000')}</label>
                <label>端口终点{enrollment_input('port_max', 'type="number" min="9000" max="25000"', '25000')}</label>
                <label>客户端 IP/CIDR{enrollment_input('client_cidrs', 'placeholder="可选，多个网段用逗号分隔"')}</label>
              </div>
              <div class="form-actions"><button>生成接入命令</button><p class="helper">私网填写 HTTP 地址。公网 HTTPS 域名会在节点上自动安装 Caddy，需先解析到节点并开放 TCP 80、443。面板服务器兼作节点时可用 Docker 网关地址。</p></div>
            </form>
          </section>
          <section id="issue-codes" class="section">
            <div class="heading"><h2>生成卡密</h2></div>
            <form class="panel" method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="generate">
              <div class="form-grid issue-grid">
                <label>卡密用途<select name="kind"><option value="activation">开通</option><option value="renewal">续期</option></select></label>
                <label>生成数量<input name="count" type="number" min="1" max="100" value="1"></label>
                <label>有效天数<input name="days" type="number" min="1" max="3650" value="30"></label>
              </div>
              <p class="helper card-format-help">卡密格式为首组类别+天数+随机补位，后面三组各 4 位大写字母或数字。开通示例 CRE30XX-XXXX-XXXX-XXXX，续期示例 REN30XX-XXXX-XXXX-XXXX。</p>
              <div class="form-actions"><button>生成卡密</button></div>
            </form>
          </section>
          <section id="licenses" class="section">
            <div class="heading"><h2>卡密与实例</h2><a class="secondary button" href="/admin#licenses">刷新列表</a></div>
            <div class="filters" hidden>
              <label>搜索记录<input id="license-search" type="search" placeholder="卡密、节点或连接地址"></label>
              <label>状态<select id="license-status"><option value="">全部状态</option>{status_options}</select></label>
            </div>
            <form id="delete-selected" method="post" action="/admin" hidden>{csrf}
              <input type="hidden" name="action" value="delete_selected">
              <label><input id="select-page" type="checkbox"> 全选本页卡密</label>
              <button type="submit" class="danger" disabled>删除所选</button>
              <span class="helper" id="license-count" aria-live="polite">最近 {len(licenses)} 条</span>
            </form>
            {licenses_table}
            <p class="helper" id="no-matches" hidden>没有符合条件的记录</p>
          </section>
          <section id="migrations" class="section">
            <div class="heading"><h2>迁移任务</h2><a href="/admin#migrations">刷新任务</a></div>
            {migrations_table}
          </section>
          <section id="renewal" class="section">
            <div class="heading"><h2>续期实例</h2></div>
            <form class="panel" method='post' action='/admin/renew'>{csrf}
            <div class="form-grid renewal-grid">
              <label>原开通卡密 ID<input name="license_id" autocomplete="off" required></label>
              <label>续期天数<input name="days" type="number" min="1" max="3650" value="30" required></label>
            </div>
              <div class="form-actions"><button>提交续期</button><p class="helper">有效实例从原到期时间延长，已到期实例从恢复时间起算</p></div>
            </form>
          </section>
          <section id="security" class="section">
            <div class="heading"><h2>账户安全</h2></div>
            <form class="panel password-form" method='post' action='/admin'>
              {csrf}
              <input type="hidden" name="action" value="change_admin_password">
              <div class="form-grid password-grid">
                <label>当前密码<input name="current_password" type="password" autocomplete="current-password" required></label>
                <label>新密码<input name="new_password" type="password" autocomplete="new-password" minlength="12" maxlength="1024" required></label>
                <label>确认新密码<input name="confirm_password" type="password" autocomplete="new-password" minlength="12" maxlength="1024" required></label>
              </div>
              <div class="form-actions"><button>更新管理员密码</button><p class="helper">新密码至少 12 个字符。更新后其他管理员会话将退出。</p></div>
            </form>
          </section>
        </main>
      </div>
    </div>""")


def migration_table(migrations, csrf):
    stages = {"prepare": "创建并检查目标", "cleanup": "清理旧容器", "cancel": "撤销目标容器"}
    states = {"pending": "等待执行", "running": "执行中", "cleanup": "等待清理", "needs_attention": "需重试",
              "succeeded": "已完成", "cancelled": "已取消", "interrupted": "旧版任务已中断", "failed": "失败"}
    rows = []
    for job_id, instance_id, source, target, phase, status, attempts, created in migrations:
        retry = "—"
        if status == "needs_attention":
            retry = f"""<form method='post' action='/admin'>{csrf}
                <input type="hidden" name="action" value="retry_migration">
                <input type="hidden" name="job_id" value="{escape(job_id)}">
                <button class="secondary">重试迁移</button></form>"""
        rows.append(f"""<tr><th scope="row" class="mono" title="{escape(job_id)}">{escape(job_id[:12])}</th>
            <td class="mono">{escape(instance_id or '—')}</td><td>{escape(source or '—')} → {escape(target or '—')}</td>
            <td>{stages.get(phase, '—')}</td><td>{states.get(status, '—')}</td><td>{attempts}</td>
            <td>{escape(display_time(created))}</td><td>{retry}</td></tr>""")
    return table("迁移任务", ("任务", "实例", "节点", "阶段", "状态", "失败次数", "提交时间（UTC+8）", "操作"), rows, "暂无迁移任务")


SCRIPT = """<script>
const activeSection = () => {
  for (const link of document.querySelectorAll('.sidebar nav a')) {
    if (link.hash === (location.hash || '#overview')) link.setAttribute('aria-current', 'location');
    else link.removeAttribute('aria-current');
  }
};
window.addEventListener('hashchange', activeSection);
activeSection();

document.addEventListener('click', event => {
  const button = event.target.closest('[data-confirm]');
  if (button && !confirm(button.dataset.confirm)) event.preventDefault();
});

const search = document.querySelector('#license-search');
if (search) {
  const status = document.querySelector('#license-status');
  const rows = [...document.querySelectorAll('#licenses tr[data-status]')];
  const bulk = document.querySelector('#delete-selected');
  const selectPage = document.querySelector('#select-page');
  const boxes = rows.flatMap(row => [...row.querySelectorAll('input[name=license_ids]')]);
  const visibleBoxes = () => boxes.filter(box => !box.closest('tr').hidden);
  function syncSelection() {
    const visible = visibleBoxes();
    const count = visible.filter(box => box.checked).length;
    selectPage.disabled = !visible.length;
    selectPage.checked = count > 0 && count === visible.length;
    selectPage.indeterminate = count > 0 && count < visible.length;
    bulk.querySelector('button').disabled = !count;
  }
  if (rows.length) bulk.hidden = false;
  selectPage.addEventListener('change', () => {
    visibleBoxes().forEach(box => box.checked = selectPage.checked);
    syncSelection();
  });
  boxes.forEach(box => box.addEventListener('change', syncSelection));
  bulk.addEventListener('submit', event => {
    if (!confirm('删除所选卡密及其关联的雷达实例？此操作无法撤销。')) event.preventDefault();
  });
  if (rows.length) document.querySelector('.filters').hidden = false;
  function filterRows() {
    const query = search.value.trim().toLocaleLowerCase();
    let visible = 0;
    for (const row of rows) {
      row.hidden = (status.value && status.value !== row.dataset.status)
        || !row.textContent.toLocaleLowerCase().includes(query);
      if (row.hidden) row.querySelectorAll('input[name=license_ids]').forEach(box => box.checked = false);
      if (!row.hidden) visible++;
    }
    document.querySelector('#license-count').textContent = '显示 ' + visible + ' / ' + rows.length + ' 条';
    document.querySelector('#no-matches').hidden = visible > 0 || rows.length === 0;
    syncSelection();
  }
  search.addEventListener('input', filterRows);
  status.addEventListener('change', filterRows);
  syncSelection();
  const sortButtons = [...document.querySelectorAll('#licenses [data-sort]')];
  for (const button of sortButtons) {
    button.addEventListener('click', () => {
      if (!rows.length) return;
      const column = Number(button.dataset.sort);
      const heading = button.closest('th');
      const ascending = heading.getAttribute('aria-sort') !== 'ascending';
      sortButtons.forEach(item => item.closest('th').removeAttribute('aria-sort'));
      heading.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
      const body = rows[0].parentElement;
      rows.sort((a, b) => a.cells[column].textContent.trim().localeCompare(
        b.cells[column].textContent.trim(), 'zh-CN', {numeric: true},
      ) * (ascending ? 1 : -1));
      body.append(...rows);
    });
  }
}

const trafficRows = [...document.querySelectorAll('[data-instance-traffic]')];
if (trafficRows.length) {
  const size = (bytes, suffix = '') => {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let unit = 0;
    while (bytes >= 1024 && unit < units.length - 1) {
      bytes /= 1024;
      unit++;
    }
    return bytes.toFixed(unit ? 1 : 0) + ' ' + units[unit] + suffix;
  };
  async function refreshTraffic() {
    try {
      const response = await fetch('/admin/traffic', {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const traffic = await response.json();
      for (const cell of trafficRows) {
        const sample = traffic[cell.dataset.instanceTraffic];
        const rate = value => value == null ? '—' : size(value, '/s');
        cell.textContent = sample ? '↑ ' + rate(sample.up) + ' · ↓ ' + rate(sample.down) : '暂无近期采样';
        if (sample) cell.nextElementSibling.textContent = '累计 ↑ ' + size(sample.tx) + ' · ↓ ' + size(sample.rx);
      }
    } catch {
      for (const cell of trafficRows) cell.textContent = '流量暂不可用';
    } finally {
      setTimeout(refreshTraffic, 15000);
    }
  }
  refreshTraffic();
}

const redeemNodeList = document.querySelector('#redeem-node-list');
if (redeemNodeList) {
  const nodeRefreshStatus = document.querySelector('#node-refresh-status');
  const refreshButton = document.querySelector('#refresh-redeem-nodes');
  const summaryName = document.querySelector('#node-summary-name');
  const summaryStatus = document.querySelector('#node-summary-status');
  const summaryFill = document.querySelector('#node-summary-fill');
  const summaryPercent = document.querySelector('#node-summary-percent');
  const summaryLimit = document.querySelector('#node-summary-limit');
  const summaryMemory = document.querySelector('#node-summary-memory');
  const summaryRates = document.querySelector('#node-summary-rates');
  const summaryInstances = document.querySelector('#node-summary-instances');
  let nodeRefreshTimer = null;
  let refreshingNodes = false;
  const bytesPerSecond = value => {
    if (value == null || !Number.isFinite(Number(value))) return '采样中';
    const units = ['B/s', 'KiB/s', 'MiB/s', 'GiB/s'];
    let rate = Math.max(0, Number(value));
    let unit = 0;
    while (rate >= 1024 && unit < units.length - 1) {
      rate /= 1024;
      unit++;
    }
    return rate.toFixed(unit ? 1 : 0) + ' ' + units[unit];
  };
  const nodePercentage = node => {
    if (node.bandwidth_percent != null && Number.isFinite(Number(node.bandwidth_percent))) {
      return Math.max(0, Number(node.bandwidth_percent));
    }
    const upload = Number(node.upload_bytes_per_second);
    const download = Number(node.download_bytes_per_second);
    const capacity = Number(node.bandwidth_mbps);
    if (node.upload_bytes_per_second == null || node.download_bytes_per_second == null || !(capacity > 0)) return null;
    const value = Math.max(upload, download) * 8 / (capacity * 1000000) * 100;
    return Number.isFinite(value) ? Math.max(0, value) : null;
  };
  const nodeRecommendationLoad = node => {
    const bandwidth = nodePercentage(node);
    const memory = Number(node.memory_usage);
    return bandwidth == null || node.memory_usage == null || !Number.isFinite(memory)
      ? Infinity : Math.max(bandwidth, memory);
  };
  const nodeStatus = percentage => percentage == null
    ? ['采样中', 'pending']
    : percentage >= 80 ? ['繁忙', 'busy']
    : percentage >= 50 ? ['一般', 'normal']
    : ['空闲', 'idle'];
  const customerNodeName = (value, index) => {
    const name = String(value || '').trim();
    return !name || name.includes('.') || name.includes(':') || name.includes('/')
      ? '节点 ' + (index + 1) : name;
  };
  function appendMeter(content, value, statusClass) {
    const track = document.createElement('span');
    track.className = 'bandwidth-track';
    track.setAttribute('role', 'progressbar');
    track.setAttribute('aria-label', '带宽占用');
    track.setAttribute('aria-valuemin', '0');
    track.setAttribute('aria-valuemax', '100');
    const width = value == null ? 0 : Math.min(100, value);
    track.setAttribute('aria-valuenow', width.toFixed(1));
    const fill = document.createElement('span');
    fill.className = 'bandwidth-fill ' + statusClass;
    fill.style.width = width.toFixed(1) + '%';
    track.append(fill);
    content.append(track);
  }
  function createNodeOption(value, selectedId, index, recommendedId) {
    const option = document.createElement('label');
    option.className = 'node-option';
    if (!value.id) option.classList.add('node-auto');
    const percentage = value.id ? nodePercentage(value) : null;
    const overloaded = Boolean(value.bandwidth_overloaded);
    let [stateLabel, stateClass] = value.id ? nodeStatus(percentage) : ['自动', 'auto'];
    if (overloaded) [stateLabel, stateClass] = ['超载', 'busy'];
    const memory = value.memory_usage == null ? '采样中' : Number(value.memory_usage).toFixed(0) + '%';
    const upload = bytesPerSecond(value.upload_bytes_per_second);
    const download = bytesPerSecond(value.download_bytes_per_second);
    const bandwidthLimit = value.bandwidth_mbps == null ? '—' : Number(value.bandwidth_mbps) + ' Mbps';
    if (value.id) {
      option.dataset.nodeId = value.id;
      option.dataset.bandwidthPercent = percentage == null ? '' : percentage.toFixed(1);
      option.dataset.bandwidthOverloaded = String(overloaded);
      option.dataset.memoryUsage = value.memory_usage == null ? '' : Number(value.memory_usage).toFixed(1);
      option.dataset.bandwidthLimit = bandwidthLimit;
      option.dataset.uploadRate = upload;
      option.dataset.downloadRate = download;
      option.dataset.active = String(Number(value.active_instances) || 0);
      option.dataset.capacity = String(Number(value.capacity) || 0);
      option.dataset.loadState = stateClass;
      option.dataset.loadLabel = stateLabel;
    }
    const radio = document.createElement('input');
    radio.type = 'radio';
    radio.name = 'node_id';
    radio.value = value.id || '';
    radio.checked = radio.value === selectedId;
    option.append(radio);

    const content = document.createElement('span');
    content.className = 'node-option-content';
    const header = document.createElement('span');
    header.className = 'node-card-header';
    const title = document.createElement('strong');
    title.textContent = value.id ? customerNodeName(value.name, index) : '自动选择';
    header.append(title);
    const badges = document.createElement('span');
    badges.className = 'node-badges';
    if (value.id && value.id === recommendedId) {
      const recommendation = document.createElement('span');
      recommendation.className = 'node-badge recommended';
      recommendation.textContent = '推荐';
      badges.append(recommendation);
    }
    const status = document.createElement('span');
    status.className = 'node-badge ' + stateClass;
    status.textContent = stateLabel;
    badges.append(status);
    header.append(badges);
    content.append(header);

    if (value.id) {
      appendMeter(content, percentage, stateClass);
      const values = document.createElement('span');
      values.className = 'node-meter-values';
      const bandwidth = document.createElement('span');
      bandwidth.append(document.createTextNode('带宽 '));
      const bandwidthValue = document.createElement('strong');
      bandwidthValue.textContent = overloaded ? '100%+' : percentage == null ? '采样中' : percentage.toFixed(1) + '%';
      const bandwidthCap = document.createElement('small');
      bandwidthCap.textContent = ' / ' + bandwidthLimit;
      bandwidth.append(bandwidthValue, bandwidthCap);
      const memoryValue = document.createElement('span');
      memoryValue.append(document.createTextNode('内存 '));
      const memoryStrong = document.createElement('strong');
      memoryStrong.textContent = memory;
      memoryValue.append(memoryStrong);
      values.append(bandwidth, memoryValue);
      content.append(values);
      const footer = document.createElement('span');
      footer.className = 'node-card-footer';
      const rates = document.createElement('span');
      rates.textContent = '↑ ' + upload + ' · ↓ ' + download;
      const instances = document.createElement('span');
      instances.textContent = '实例 ' + (Number(value.active_instances) || 0) + ' / ' + (Number(value.capacity) || 0);
      footer.append(rates, instances);
      content.append(footer);
    } else {
      const hint = document.createElement('small');
      hint.className = 'node-auto-help';
      hint.textContent = '根据访问网络和节点负载分配';
      content.append(hint);
    }
    option.append(content);
    return option;
  }
  function updateNodeSummary() {
    const selected = redeemNodeList.querySelector('input[name="node_id"]:checked');
    const option = selected?.closest('.node-option');
    if (!option || !option.dataset.nodeId) {
      summaryName.textContent = '自动选择';
      summaryStatus.textContent = '自动';
      summaryStatus.className = 'node-badge auto';
      summaryFill.className = 'bandwidth-fill idle';
      summaryFill.style.width = '0%';
      summaryPercent.textContent = '自动';
      summaryLimit.textContent = '';
      summaryMemory.textContent = '—';
      summaryRates.textContent = '根据访问网络和节点负载分配';
      summaryInstances.textContent = '';
      return;
    }
    const percentage = option.dataset.bandwidthPercent === '' ? null : Number(option.dataset.bandwidthPercent);
    const overloaded = option.dataset.bandwidthOverloaded === 'true';
    const stateClass = option.dataset.loadState || 'pending';
    summaryName.textContent = option.querySelector('.node-card-header strong').textContent;
    summaryStatus.textContent = overloaded ? '超载' : option.dataset.loadLabel || '采样中';
    summaryStatus.className = 'node-badge ' + stateClass;
    summaryFill.className = 'bandwidth-fill ' + stateClass;
    summaryFill.style.width = (percentage == null ? 0 : Math.min(100, percentage)) + '%';
    summaryPercent.textContent = overloaded ? '100%+' : percentage == null ? '采样中' : percentage.toFixed(1) + '%';
    summaryLimit.textContent = ' / ' + option.dataset.bandwidthLimit;
    summaryMemory.textContent = option.dataset.memoryUsage === '' ? '采样中' : Number(option.dataset.memoryUsage).toFixed(0) + '%';
    summaryRates.textContent = '↑ ' + option.dataset.uploadRate + ' · ↓ ' + option.dataset.downloadRate;
    summaryInstances.textContent = '实例 ' + option.dataset.active + ' / ' + option.dataset.capacity;
  }
  redeemNodeList.addEventListener('change', updateNodeSummary);
  async function refreshRedeemNodes() {
    if (refreshingNodes) return;
    refreshingNodes = true;
    refreshButton.disabled = true;
    try {
      const response = await fetch('/api/redeem-nodes', {cache: 'no-store'});
      if (!response.ok) throw new Error('Node availability unavailable');
      const data = await response.json();
      const nodes = Array.isArray(data.nodes) ? data.nodes : [];
      nodes.sort((left, right) => nodeRecommendationLoad(left) - nodeRecommendationLoad(right));
      const recommendedId = nodes.find(node => nodeRecommendationLoad(node) < 80 && !node.bandwidth_overloaded)?.id;
      const selectedId = redeemNodeList.querySelector('input[name="node_id"]:checked')?.value || '';
      const selectedNodeExists = nodes.some(node => node.id === selectedId);
      const keepSelection = !selectedId || selectedNodeExists ? selectedId : '';
      const fragment = document.createDocumentFragment();
      fragment.append(createNodeOption({id: '', name: '自动选择'}, keepSelection, 0, recommendedId));
      nodes.forEach((node, index) => fragment.append(createNodeOption(node, keepSelection, index, recommendedId)));
      if (!nodes.length) {
        const empty = document.createElement('p');
        empty.className = 'node-empty';
        empty.textContent = '暂时没有在线且有容量的节点';
        fragment.append(empty);
      }
      redeemNodeList.replaceChildren(fragment);
      updateNodeSummary();
      nodeRefreshStatus.textContent = nodes.length ? '实时资源每 15 秒刷新' : '当前没有可用节点';
    } catch {
      nodeRefreshStatus.textContent = '节点信息暂时无法刷新，稍后重试';
    } finally {
      refreshingNodes = false;
      refreshButton.disabled = false;
      clearTimeout(nodeRefreshTimer);
      nodeRefreshTimer = setTimeout(refreshRedeemNodes, 15000);
    }
  }
  refreshButton.addEventListener('click', refreshRedeemNodes);
  updateNodeSummary();
  refreshRedeemNodes();
}

for (const button of document.querySelectorAll('[data-copy], [data-copy-text]')) {
  button.addEventListener('click', async () => {
    const target = document.getElementById(button.dataset.copy);
    const value = button.dataset.copyText ?? target.textContent;
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
      } else {
        const field = document.createElement('textarea');
        field.value = value;
        field.style.position = 'fixed';
        field.style.opacity = '0';
        document.body.append(field);
        try {
          field.select();
          if (!document.execCommand('copy')) throw new Error('Copy unavailable');
        } finally {
          field.remove();
          button.focus();
        }
      }
      button.textContent = '已复制';
    } catch {
      button.textContent = '请手动复制';
    }
  });
}
</script>"""
