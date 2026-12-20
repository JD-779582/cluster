"""HTML for the NexoRadar administration and customer pages."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import escape
import math
from pathlib import Path

from payment_gateway import calculate_payment_total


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
  <title>{title} · 云汐雷达 Yunsea</title>
  <style>{STYLE}</style>
</head>
<body>
{body}
{SCRIPT}
</body>
</html>"""


BRAND = """<div class="brand"><span class="brand-mark" aria-hidden="true"></span><span>云汐雷达 <span lang="en">Yunsea</span></span></div>"""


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
    return percentage if percentage is not None else math.inf


def node_priority(node):
    try:
        priority = int(node.get("priority", 1))
    except (TypeError, ValueError):
        return 1
    return priority if priority > 0 else 1


def redeem_node_picker(nodes):
    ordered_nodes = sorted(
        nodes,
        key=lambda node: (node_priority(node), node_recommendation_load(node)),
    )
    recommended_id = ordered_nodes[0]["id"] if ordered_nodes else None
    options = []
    for position, node in enumerate(ordered_nodes):
        node_id = escape(str(node["id"]), quote=True)
        name = escape(customer_node_name(node.get("name"), position))
        priority = node_priority(node)
        percentage = bandwidth_percent(node)
        percent_label = "采样中" if percentage is None else f"{percentage:.1f}%"
        percent_width = 0 if percentage is None else min(100, percentage)
        capacity_label = "—" if not node.get("bandwidth_mbps") else f"{float(node['bandwidth_mbps']):g} Mbps"
        state_label, state_class = node_load_label(percentage)
        overloaded = bool(node.get("bandwidth_overloaded"))
        if overloaded:
            state_label, state_class = "超载", "busy"
            percent_label = "100%+"
        recommendation = '<span class="node-badge recommended">推荐</span>' if node["id"] == recommended_id else ""
        percent_data = "" if percentage is None else f"{percentage:.1f}"
        options.append(f"""<label class="node-option" data-node-id="{node_id}" data-node-priority="{priority}" data-bandwidth-percent="{percent_data}" data-bandwidth-overloaded="{str(overloaded).lower()}" data-bandwidth-limit="{escape(capacity_label, quote=True)}" data-load-state="{state_class}" data-load-label="{state_label}">
          <input type="radio" name="node_id" value="{node_id}">
          <span class="node-option-content">
          <span class="node-card-header"><strong>{name}</strong><span class="node-badges">{recommendation}<span class="node-badge {state_class}">{state_label}</span></span></span>
            <span class="bandwidth-track" role="progressbar" aria-label="带宽占用" aria-valuemin="0" aria-valuemax="100" aria-valuenow="{percent_width:.1f}"><span class="bandwidth-fill {state_class}" style="width:{percent_width:.1f}%"></span></span>
            <span class="node-meter-values"><span>带宽占用 <strong>{percent_label}</strong> <small>/ {capacity_label}</small></span></span>
          </span>
        </label>""")
    availability = "" if nodes else '<p class="node-empty" data-node-empty>暂时没有在线且有容量的节点</p>'
    return f"""<section class="node-picker" role="group" aria-labelledby="redeem-node-heading">
      <header class="flow-heading">
        <span class="flow-step">步骤 1</span>
        <div><h2 class="node-picker-title" id="redeem-node-heading">选择雷达节点</h2><p class="helper">自动模式优先选择数字较小的节点，同级按访问网段和负载分配</p></div>
        <span class="node-count-inline"><strong id="redeem-node-count">{len(nodes)}</strong><span>个可选节点</span></span>
        <button type="button" class="secondary node-refresh" id="refresh-redeem-nodes">刷新资源</button>
      </header>
      <div class="node-options" id="redeem-node-list" aria-live="polite">
        <label class="node-option node-auto"><input type="radio" name="node_id" value="" checked>
          <span class="node-option-content"><span class="node-card-header"><strong>自动选择</strong><span class="node-badge auto">自动</span></span><small class="node-auto-help">根据访问网络和节点负载分配</small></span>
        </label>
        {"".join(options)}{availability}
      </div>
      <div class="node-legend" aria-label="带宽负载说明"><span><i></i>空闲 &lt; 50%</span><span class="normal"><i></i>一般 50–80%</span><span class="busy"><i></i>繁忙 ≥ 80%</span></div>
      <small class="node-refresh-status" id="node-refresh-status">带宽信息每 30 秒刷新</small>
    </section>"""


def customer_page(mode, message, results, error, node_options=(), renewal_instance=None, activation_code="", admin_login_path="/admin", return_to="/admin"):
    if mode == "login":
        title = "管理员登录"
        return document(title, f"""<main class="auth-shell">
          <header class="auth-header">{BRAND}<span class="auth-product-label">集群控制台</span></header>
          <section class="auth-card" aria-labelledby="auth-title">
            <aside class="auth-context">
              <p class="auth-context-label">云汐雷达 Yunsea / 管理</p>
              <h2>集群控制台</h2>
              <p>集中管理雷达节点、服务实例与卡密。</p>
              <ul class="auth-capabilities">
                <li><span>01</span>节点状态与容量</li>
                <li><span>02</span>卡密和实例管理</li>
                <li><span>03</span>迁移与服务续期</li>
              </ul>
            </aside>
            <div class="auth-form-panel">
              <div class="auth-heading"><p class="eyebrow">管理员入口</p><h1 id="auth-title">登录管理面板</h1><p class="helper">输入管理员密码以继续</p></div>
              {notice(message, error=True)}
              <form class="form-stack" method='post' action='{escape(admin_login_path, quote=True)}'>
                <input type="hidden" name="return_to" value="{escape(return_to, quote=True)}">
                <label>管理员密码<input name="password" type="password" autocomplete="current-password" required></label>
                <button>登录</button>
              </form>
              <a class="auth-back" href="/">返回用户兑换</a>
            </div>
          </section>
          <p class="auth-footnote">仅供授权管理员使用</p>
        </main>""")

    renewing = mode == "renew"
    available_node_count = len(node_options)
    title = "续期雷达" if renewing else "开通雷达"
    route = "/renew" if renewing else "/redeem"
    if renewing:
        fields = renewal_fields(renewal_instance, activation_code)
    else:
        fields = f"""
          <div class="redeem-layout">
            {redeem_node_picker(node_options)}
            <section class="redeem-code-panel" aria-labelledby="redeem-code-heading">
              <header class="flow-heading">
                <span class="flow-step">步骤 2</span>
                <div><h2 id="redeem-code-heading">输入开通卡密</h2><p class="helper" id="code-help">支持多张卡密，每行一张</p></div>
              </header>
              <label for="redeem-codes">卡密</label>
              <textarea id="redeem-codes" name="codes" rows="5" autocomplete="off" spellcheck="false" placeholder="每行输入一张卡密" required aria-describedby="code-help"></textarea>
              <small class="input-meta" id="redeem-code-meta">已输入 0 行 · 有效 0 张</small>
              <button>验证并开通</button>
            </section>
          </div>"""
    current_open = ' aria-current="page"' if not renewing else ""
    current_renew = ' aria-current="page"' if renewing else ""
    return document(title, f"""<div class="customer-app-shell">
      <header class="customer-topbar">
        <div class="customer-topbar-inner">
          <a class="brand brand-link" href="/"><span class="brand-mark" aria-hidden="true"></span><span>云汐雷达 Yunsea</span></a>
          <span class="customer-brand-note">共享雷达接入服务</span>
          <nav class="customer-switch" aria-label="服务类型">
            <a href="/"{current_open}>开通雷达</a>
            <a href="/renew"{current_renew}>续期雷达</a>
            <a href="/renew/pay">在线续期</a>
          </nav>
        </div>
      </header>
      <main class="customer-main">
        <section class="customer-intro" aria-label="服务说明">
          <div class="customer-page-heading">
            <div>
              <p class="customer-overline">{"节点接入 / 开通" if not renewing else "服务管理 / 续期"}</p>
              <h1>{title}</h1>
              <p>{"依次选择节点，再提交卡密获取连接地址" if not renewing else "先确认要续期的实例，再输入续期卡密"}</p>
            </div>
          </div>
          <ol class="customer-steps" aria-label="操作步骤">
            {('<li><span>01</span><strong>选择节点</strong></li><li><span>02</span><strong>输入卡密</strong></li><li><span>03</span><strong>获取连接地址</strong></li>' if not renewing else '<li><span>01</span><strong>确认续期实例</strong></li><li><span>02</span><strong>输入续期卡密</strong></li><li><span>03</span><strong>确认续期</strong></li>')}
          </ol>
        </section>
        {notice(message, error)}
        {result_cards(results)}
        <form class="customer-form{' renewal-form' if renewing else ' redeem-form'}" method='post' action='{route}'>
          {fields}
        </form>
        {'''<section class="customer-output-guide" aria-label="兑换后获得的连接信息">
          <p>兑换成功后显示</p>
          <dl>
            <div><dt>服务器地址</dt><dd>域名或 IP</dd></div>
            <div><dt>端口</dt><dd>服务端口</dd></div>
            <div><dt>雷达地址</dt><dd>服务器地址:端口</dd></div>
          </dl>
        </section>''' if not renewing and not results else ''}
      </main>
    </div>""")


def payment_shop_page(message="", error=False, settings=None, activation_code=""):
    settings = settings or {}
    test_mode = bool(settings.get("test_mode"))
    enabled = test_mode or bool(settings.get("enabled"))
    availability = (
        '<p class="payment-availability"><span class="state warn">本地模拟付款</span>不会扣款，仅用于测试续期订单。</p>'
        if test_mode else
        '<p class="payment-availability"><span class="state good">在线支付可用</span>付款成功后自动延长实例有效期。</p>'
        if enabled else
        '<p class="payment-availability"><span class="state warn">在线支付暂未开放</span>可使用续费卡密续期。</p>'
    )
    disabled = "" if enabled else " disabled"
    renewal_fee, renewal_total = calculate_payment_total(
        settings.get("renewal_price", "45.00"), settings.get("fee_percent", "0"), settings.get("fee_fixed", "0"),
    )
    return document("在线续期", f"""<div class="customer-app-shell">
      <header class="customer-topbar"><div class="customer-topbar-inner">
        <a class="brand brand-link" href="/"><span class="brand-mark" aria-hidden="true"></span><span>云汐雷达 Yunsea</span></a>
        <span class="customer-brand-note">共享雷达接入服务</span>
        <nav class="customer-switch" aria-label="服务类型"><a href="/">开通雷达</a><a href="/renew">卡密续期</a><a href="/renew/pay" aria-current="page">在线续期</a></nav>
      </div></header>
      <main class="customer-main payment-shop renewal-checkout">
        <section class="customer-intro"><p class="customer-overline">雷达服务 / 在线续期</p><h1>在线续期雷达</h1><p>验证开通卡密后直接延长对应实例，无需兑换续费卡密。</p></section>
        {notice(message, error)}
        {availability}
        <form class="payment-order-form" method="post" action="/renew/pay">
          <label class="activation-code-field">开通卡密<input name="activation_code" value="{escape(activation_code, quote=True)}" autocomplete="off" spellcheck="false" placeholder="CRE30XX-XXXX-XXXX-XXXX" required><small>可续期未到期或已到期但容器仍保留的实例</small></label>
          <section class="renewal-price-card"><span>续期套餐</span><strong>30 天</strong><p>服务 ¥{renewal_total - renewal_fee:.2f} · 手续费 ¥{renewal_fee:.2f}</p><b>应付 ¥{renewal_total:.2f}</b></section>
          <fieldset class="payment-methods">
            <legend>支付方式</legend>
            <div class="payment-method-options">
              <label class="payment-method-choice"><input type="radio" name="method" value="alipay" checked required{disabled}><span class="payment-method-icon alipay" aria-hidden="true">支</span><span class="payment-method-copy"><strong>支付宝</strong><small>使用支付宝付款</small></span></label>
              <label class="payment-method-choice"><input type="radio" name="method" value="wxpay" required{disabled}><span class="payment-method-icon wechat" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M9.5 3.5c-4 0-7.2 2.6-7.2 5.9 0 1.9 1.1 3.6 2.8 4.7l-.7 2.4 2.7-1.3c.8.2 1.6.3 2.4.3h.5a5.1 5.1 0 0 1-.3-1.7c0-3.1 2.8-5.6 6.3-5.6h.7c-.6-2.7-3.5-4.7-7.2-4.7Z"/><path d="M22 13.5c0-2.7-2.7-4.8-5.9-4.8s-5.9 2.1-5.9 4.8 2.7 4.8 5.9 4.8c.7 0 1.3-.1 1.9-.3l2.2 1-.6-1.9c1.5-.9 2.4-2.1 2.4-3.6Z"/></svg></span><span class="payment-method-copy"><strong>微信支付</strong><small>使用微信扫码付款</small></span></label>
            </div>
          </fieldset>
          <button type="submit" class="payment-submit"{disabled}>{'模拟在线续期' if test_mode else '确认并前往付款'}</button>
          <p class="helper">支付完成后，实例到期时间会增加 30 天。开通新实例仍使用开通卡密。</p>
        </form>
      </main>
    </div>""")


def payment_order_page(order, code="", error="", qr_svg="", auto_refresh=True, test_mode=False, payment_method=""):
    status_labels = {"pending": "等待支付确认", "fulfilled": "支付完成", "failed": "订单失败", "expired": "订单已过期"}
    status = str(order.get("status", "pending"))
    is_paid = status == "fulfilled"
    renewal_payment = bool(order.get("target_license_id"))
    result = ""
    payment_method = payment_method or order.get("method", "")
    if is_paid:
        if renewal_payment:
            result = f'''<section class="payment-delivery payment-renewal-complete"><p class="payment-success-mark">续期已完成</p><p>该实例的到期时间已延长 {int(order.get('days', 30))} 天。</p><dl><div><dt>雷达地址</dt><dd class="mono">{escape(str(order.get('address') or '—'))}</dd></div><div><dt>新到期时间</dt><dd>{escape(display_time(order.get('expires_at')))}</dd></div></dl><a class="button" href="/renew">返回续期页面</a></section>'''
        elif code:
            result = f'''<section class="payment-delivery"><p>卡密已生成，请复制保存。</p><code class="mono" id="payment-code">{escape(code)}</code><button type="button" class="secondary copy" data-copy="payment-code">复制卡密</button><a class="button" href="/renew">返回卡密续期</a></section>'''
        else:
            result = '<section class="payment-delivery"><p class="payment-success-mark">支付已完成</p><p>订单关联的交付内容暂不可读取，请联系管理员并提供订单编号。</p></section>'
    elif status == "pending":
        qr = f'<img class="payment-qr" src="data:image/svg+xml;base64,{qr_svg}" alt="易支付二维码">' if qr_svg else ""
        refresh_script = '<script>window.setTimeout(function(){window.location.reload()},5000)</script>' if auto_refresh else ""
        if test_mode:
            result = f'''<section class="payment-pending"><p class="payment-test-notice">本地测试模式，不会产生真实扣款。</p>
              <form method="post" action="/payments/test/confirm"><input type="hidden" name="order_no" value="{escape(str(order.get('order_no', '')), quote=True)}"><button type="submit">模拟付款成功</button></form>
            </section>'''
        elif payment_method == "wxpay" and qr_svg:
            amount = float(order.get("amount", 0))
            result = f'''<section class="wechat-payment-layout">
              <div class="wechat-scan-panel">
                <div class="wechat-scan-heading"><span class="payment-method-icon wechat" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M9.5 3.5c-4 0-7.2 2.6-7.2 5.9 0 1.9 1.1 3.6 2.8 4.7l-.7 2.4 2.7-1.3c.8.2 1.6.3 2.4.3h.5a5.1 5.1 0 0 1-.3-1.7c0-3.1 2.8-5.6 6.3-5.6h.7c-.6-2.7-3.5-4.7-7.2-4.7Z"/><path d="M22 13.5c0-2.7-2.7-4.8-5.9-4.8s-5.9 2.1-5.9 4.8 2.7 4.8 5.9 4.8c.7 0 1.3-.1 1.9-.3l2.2 1-.6-1.9c1.5-.9 2.4-2.1 2.4-3.6Z"/></svg></span><div><h2>微信扫码支付</h2><p>打开微信，扫一扫下方二维码</p></div></div>
                <div class="wechat-qr-frame">{qr}</div>
                <p class="wechat-scan-caption">请使用微信扫码完成续期付款</p>
              </div>
              <aside class="wechat-order-panel">
                <span class="payment-status-indicator"><i></i>等待支付确认</span>
                <p class="wechat-order-label">雷达服务在线续期</p>
                <strong class="wechat-order-amount">¥{amount:.2f}</strong>
                <dl class="wechat-order-details"><div><dt>续期时长</dt><dd>{int(order.get('days', 30))} 天</dd></div><div><dt>服务金额</dt><dd>¥{float(order.get('base_amount', amount)):.2f}</dd></div><div><dt>手续费</dt><dd>¥{float(order.get('fee_amount', 0)):.2f}</dd></div><div><dt>订单编号</dt><dd class="mono">{escape(str(order.get('order_no', '')))}</dd></div></dl>
                <p class="wechat-poll-note">本页每 5 秒自动检查付款状态，完成付款后会显示续期结果</p>
                <button type="button" class="secondary wechat-refresh" onclick="window.location.reload()">我已完成支付，检查状态</button>
              </aside>
            </section>{refresh_script}'''
        else:
            result = f'<section class="payment-pending">{qr}<p class="helper">支付平台确认后，页面会自动更新。请勿重复付款。</p></section>{refresh_script}'
    elif error:
        result = f'<p class="notice alert" role="alert">{escape(error)}</p>'
    if status == "pending" and order.get("failure_reason") == "gateway_timeout":
        result += '<p class="notice warning" role="status">易支付响应超时，暂时无法确认订单是否已创建。页面会检查支付回调，请先勿重复付款。</p>'
    if order.get("base_amount") is not None and Decimal(str(order.get("base_amount", 0))) > 0:
        summary = (
            f"服务 ¥{float(order['base_amount']):.2f} + 手续费 ¥{float(order.get('fee_amount', 0)):.2f} "
            f"· 应付 ¥{float(order.get('amount', 0)):.2f}"
        )
    else:
        summary = f"{int(order.get('days', 30))} 天 · ¥{float(order.get('amount', 0)):.2f}"
    title = "微信扫码支付" if status == "pending" and payment_method == "wxpay" else "支付结果"
    return document(title, f"""<div class="customer-app-shell">
      <header class="customer-topbar"><div class="customer-topbar-inner"><a class="brand brand-link" href="/"><span class="brand-mark" aria-hidden="true"></span><span>云汐雷达 Yunsea</span></a><span class="customer-brand-note">支付订单</span></div></header>
      <main class="customer-main payment-order-result{' wechat-payment-result' if status == 'pending' and payment_method == 'wxpay' else ''}">
        <p class="customer-overline">订单 {escape(str(order.get('order_no', '')))}</p>
        <h1>{'续期完成' if is_paid and renewal_payment else '支付完成' if is_paid else '等待支付确认' if payment_method == 'wxpay' and status == 'pending' else escape(status_labels.get(status, '订单状态'))}</h1>
        <p class="payment-order-summary">{escape(str(order.get('kind_label', '雷达服务')))} · {summary}</p>
        {result}
        <p class="helper"><a href="/renew/pay">返回在线续期</a>　<a href="/">开通雷达</a></p>
      </main>
    </div>""")


def renewal_fields(instance=None, activation_code=""):
    if not instance:
        return f"""<section class="renewal-step-card" aria-labelledby="renew-instance-heading">
          <header class="flow-heading"><span class="flow-step">步骤 1</span><div><h2 id="renew-instance-heading">查找续期实例</h2><p class="helper">使用原开通卡密验证归属，只显示该卡密关联的实例</p></div></header>
          <label>原开通卡密<input name="activation_code" value="{escape(activation_code, quote=True)}" autocomplete="off" spellcheck="false" placeholder="CRE30XX-XXXX-XXXX-XXXX" required></label>
          <button class="secondary" type="submit" name="action" value="lookup_instance">查询实例</button>
        </section>"""

    state_label = {"active": "运行中", "paused": "已暂停", "expired": "已到期"}.get(instance.get("status"), "状态待确认")
    raw_expiry = str(instance.get("expires_at") or "")
    expiry = display_time(raw_expiry) if raw_expiry else "—"
    return f"""<input type="hidden" name="activation_code" value="{escape(activation_code, quote=True)}">
      <section class="renewal-step-card" aria-labelledby="renew-instance-heading">
        <header class="flow-heading"><span class="flow-step">步骤 1</span><div><h2 id="renew-instance-heading">确认续期实例</h2><p class="helper">已通过原开通卡密找到对应服务</p></div><a class="secondary button" href="/renew">重新选择</a></header>
        <article class="renewal-instance-card">
          <div><span>雷达实例</span><strong>{escape(instance.get('node_name') or '雷达节点')}</strong><code class="mono">{escape(instance.get('id') or '')[:12]}</code></div>
          <div><span>连接地址</span><strong class="mono renewal-address">{escape(instance.get('address') or '—')}</strong></div>
          <div><span>当前状态</span><strong class="state good">{state_label}</strong></div>
          <div><span>当前到期时间</span><strong class="mono renewal-expiry">{escape(expiry)}</strong></div>
        </article>
      </section>
      <section class="renewal-step-card" aria-labelledby="renew-code-heading">
        <header class="flow-heading"><span class="flow-step">步骤 2</span><div><h2 id="renew-code-heading">输入续期卡密</h2><p class="helper">卡密内含续期天数，验证通过后立即延长有效期</p></div></header>
        <label>续期卡密<input name="renewal_code" autocomplete="off" spellcheck="false" placeholder="REN30XX-XXXX-XXXX-XXXX" required></label>
        <section class="renewal-preview" id="renewal-preview" data-original-expiry="{escape(raw_expiry, quote=True)}" data-instance-status="{escape(str(instance.get('status') or ''), quote=True)}" aria-live="polite">
          <div class="renewal-preview-heading"><strong>续期预览</strong><span id="renewal-preview-state">等待输入续期卡密</span></div>
          <dl>
            <div><dt>卡密识别</dt><dd id="renewal-preview-days">—</dd></div>
            <div><dt>原到期</dt><dd class="mono">{escape(expiry)}</dd></div>
            <div><dt>新到期</dt><dd id="renewal-preview-expiry" class="mono">输入卡密后计算</dd></div>
          </dl>
          <p class="renewal-preview-help" id="renewal-preview-help">最终有效期以服务器验证结果为准。</p>
        </section>
        <button class="btn-primary" type="submit" name="action" value="confirm_renewal">验证卡密并续期</button>
      </section>"""


ADMIN_PAGE_SUFFIXES = {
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
}


def admin_page_paths(admin_login_path="/admin"):
    return {
        view: admin_login_path.rstrip("/") + suffix
        for view, suffix in ADMIN_PAGE_SUFFIXES.items()
    }


ADMIN_PAGE_PATHS = admin_page_paths()


def table(title, headings, rows, empty, table_class="", table_id=""):
    headers = "".join(f'<th scope="col">{heading}</th>' for heading in headings)
    if not rows:
        rows = [f'<tr data-empty><td class="empty" colspan="{len(headings)}">{empty}</td></tr>']
    id_attribute = f' id="{escape(table_id, quote=True)}"' if table_id else ""
    wrapper_class = f"table-wrap {table_class}-wrap" if table_class else "table-wrap"
    return f"""<div class="{escape(wrapper_class, quote=True)}" tabindex="0" role="region" aria-label="{title}">
      <table{id_attribute} class="{table_class}"><thead><tr>{headers}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>"""


def admin_page(nodes, node_counts, licenses, license_counts, is_healthy, csrf_token, message, error, enrollment_error=None, migrations=(), view="overview", admin_login_path="/admin", pending_admin_login_path="", payment_config=None, payment_orders=(), public_url=""):
    if view not in ADMIN_PAGE_PATHS:
        view = "overview"
    page_routes = admin_page_paths(admin_login_path)
    admin_home_path = escape(admin_login_path, quote=True)
    return_path = page_routes[view]
    csrf = (
        f"<input type='hidden' name='csrf_token' value='{escape(csrf_token, quote=True)}'>"
        f"<input type='hidden' name='return_to' value='{escape(return_path, quote=True)}'>"
    )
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
    overview_rows = []
    nodes_by_id = {node["id"]: node for node in nodes}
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
        node_id = escape(node["id"], quote=True)
        node_name = escape(node["name"])
        api_url = escape(node["api_url"])
        priority = node_priority(node)
        loopback_api_hint = (
            '<small class="node-api-warning">回环地址指向中央面板自身</small>'
            if not node.get("api_ok") and any(value in node["api_url"].lower() for value in ("127.0.0.1", "localhost", "[::1]"))
            else ""
        )
        cpu = float(node.get("cpu_usage", 0))
        memory = float(node.get("memory_usage", 0))
        disk = float(node.get("disk_usage", 0))
        node_rows.append(f"""<tr>
          <th scope="row" data-label="节点"><span class="node-table-name">{node_name}</span><small class="mono">{escape(node['id'])}</small></th>
          <td data-label="状态"><span class="state {tone}">{state}</span></td>
          <td class="mono" data-label="实例 / 容量">{count}<span class="subtle"> / {node['capacity']}</span></td>
          <td class="mono" data-label="CPU">{cpu:.1f}%</td>
          <td class="mono" data-label="内存">{memory:.1f}%</td>
          <td class="mono" data-label="磁盘">{disk:.1f}%</td>
          <td data-label="客户连接地址"><form class="inline-control node-host-form" method="post" action="/admin">{csrf}
            <input type="hidden" name="action" value="set_node_host"><input type="hidden" name="node_id" value="{node_id}">
            <input class="mono" name="public_host" aria-label="{node_name} 客户连接地址" title="{host}" value="{host}" maxlength="253" required><button class="secondary">保存</button>
          </form></td>
          <td data-label="控制 API"><span class="mono node-api-cell node-api-address" title="{api_url}">{api_url}</span>{loopback_api_hint}</td>
          <td data-label="优先级"><form class="inline-control node-priority-form" method="post" action="/admin">{csrf}
            <input type="hidden" name="action" value="set_node_priority"><input type="hidden" name="node_id" value="{node_id}">
            <input class="mono priority-input" type="number" name="priority" min="1" max="9999" value="{priority}" aria-label="{node_name} 节点优先级" required><button class="secondary">保存</button>
          </form></td>
          <td data-label="带宽上限"><form class="inline-control node-bandwidth-form" method="post" action="/admin">{csrf}
            <input type="hidden" name="action" value="set_node_bandwidth"><input type="hidden" name="node_id" value="{node_id}">
            <input class="mono bandwidth-input" type="number" name="bandwidth_mbps" min="1" max="100000" value="{int(node.get('bandwidth_mbps', 100))}" aria-label="{node_name} 带宽上限 Mbps" required><span>Mbps</span><button class="secondary">保存</button>
          </form></td>
          <td data-label="调度状态"><form class="inline-control node-state-form" method="post" action="/admin">{csrf}
            <input type="hidden" name="action" value="set_node_state"><input type="hidden" name="node_id" value="{node_id}">
            <select name="state" aria-label="{node_name} 调度状态">{mode_options}</select><button class="secondary">更新</button>
          </form></td>
          <td data-label="操作"><form method="post" action="/admin">{csrf}
            <input type="hidden" name="action" value="delete_node"><input type="hidden" name="node_id" value="{node_id}">
            <button class="danger node-delete-button" data-confirm="确认删除节点 {node_name}？该节点必须已停止调度且没有关联实例或未完成任务。此操作仅移除面板登记和凭证，不会停止服务器或删除 Docker 容器。">删除节点</button>
          </form><small class="node-delete-note">仅移除面板登记</small></td>
        </tr>""")
        overview_rows.append(f"""<tr>
          <th scope="row" data-label="节点"><span class="node-table-name">{node_name}</span><small class="mono">{escape(node['id'])}</small></th>
          <td data-label="状态"><span class="state {tone}">{state}</span></td>
          <td class="mono" data-label="实例 / 容量">{count}<span class="subtle"> / {node['capacity']}</span></td>
          <td class="mono" data-label="CPU">{cpu:.1f}%</td>
          <td class="mono" data-label="内存">{memory:.1f}%</td>
          <td class="mono" data-label="磁盘">{disk:.1f}%</td>
          <td><a class="table-link" href="{page_routes['nodes']}">管理节点</a></td>
        </tr>""")

    activation_rows = []
    renewal_rows = []
    for license_id, prefix, days, kind, state, node_id, address, expires, _traffic_rx, _traffic_tx, instance_id, container_name, instance_state, full_code in licenses:
        action = ""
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
                action += f"""<details class="license-migration">
              <summary class="secondary">迁移</summary>
              <form class="license-migration-form" method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="migrate_instance">
              <input type="hidden" name="license_id" value="{escape(license_id)}">
              <input type="hidden" name="source_node_id" value="{escape(node_id)}">
              <select name="target_node_id" aria-label="目标节点">{options}</select>
              <button class="secondary" data-confirm="迁移完成后客户需要使用新的域名和端口。提交迁移？">确认迁移</button>
            </form>
            </details>"""
        display_state = "paused" if kind == "activation" and state == "used" and instance_state == "paused" else state
        tone = {"new": "neutral", "used": "good", "creating": "warn", "paused": "warn"}.get(display_state, "bad")
        code_id = f"card-code-{license_id}"
        if full_code:
            code_cell = f'''<div class="license-code"><code class="mono" id="{escape(code_id, quote=True)}">{escape(full_code)}</code><button type="button" class="secondary copy" data-copy="{escape(code_id, quote=True)}" aria-label="复制完整卡密">复制</button></div>'''
        else:
            code_cell = f'<span class="mono legacy-code" title="旧版本未保存可恢复的卡密原文">{escape(prefix)}…</span><small>旧卡密无法恢复</small>'
        checkbox = f'<input type="checkbox" name="license_ids" value="{escape(license_id, quote=True)}" form="delete-selected" aria-label="选择此卡密">'
        state_cell = f'<span class="state {tone}">{"已暂停" if display_state == "paused" else escape(LICENSE_STATUS.get(state, state))}</span>'
        delete_form = f"""<form method='post' action='/admin'>{csrf}
          <input type="hidden" name="action" value="delete_license">
          <input type="hidden" name="license_id" value="{escape(license_id, quote=True)}">
          <button class="danger" data-confirm="删除卡密及其关联的雷达实例？此操作无法撤销。">删除</button>
        </form>"""
        action += delete_form
        source_node = nodes_by_id.get(node_id)
        if (kind == "activation" and instance_id and instance_state in ("active", "paused", "expired")
                and source_node and not source_node.get("api_ok")):
            action += f"""<form method='post' action='/admin'>{csrf}
              <input type="hidden" name="action" value="forget_unreachable_instance">
              <input type="hidden" name="license_id" value="{escape(license_id, quote=True)}">
              <button class="secondary" data-confirm="只会从面板移除卡密和实例记录，不会删除旧服务器容器。请先在旧服务器停止并删除 {escape(container_name or '对应的 nexoradar 容器', quote=True)}。确认已经手动删除容器？">移除记录</button>
            </form>"""

        if kind == "activation":
            traffic = (
                f'<span data-instance-traffic="{escape(instance_id, quote=True)}">等待采样</span>'
                if instance_id and state == "used" and instance_state == "active" else "—"
            )
            instance_label = escape(address or node_id or "—")
            instance_title = " ".join(value for value in (node_id, container_name, address) if value)
            activation_rows.append(f"""<tr data-kind="activation" data-status="{escape(state)}" data-node-id="{escape(node_id or '', quote=True)}" data-instance-state="{escape(instance_state or '', quote=True)}">
              <td data-label="选择">{checkbox}</td>
              <th scope="row" data-label="卡密">{code_cell}</th>
              <td data-label="期限">{days} 天</td>
              <td data-label="状态">{state_cell}</td>
              <td class="mono" data-label="雷达实例 / 地址" title="{escape(instance_title)}">{instance_label}</td>
              <td data-label="到期时间（UTC+8）" title="{escape(display_time(expires))}">{escape(display_time(expires))}</td>
              <td class="mono" data-label="流量">{traffic}</td>
              <td data-label="操作">{action}</td>
            </tr>""")
        else:
            renewal_rows.append(f"""<tr data-kind="renewal" data-status="{escape(state)}">
              <td data-label="选择">{checkbox}</td>
              <th scope="row" data-label="卡密">{code_cell}</th>
              <td data-label="期限">{days} 天</td>
              <td data-label="状态">{state_cell}</td>
              <td data-label="操作">{action}</td>
            </tr>""")

    nodes_table = table(
        "雷达节点",
        ("节点", "状态", "实例 / 容量", "CPU", "内存", "磁盘", "客户连接地址", "控制 API", "优先级", "带宽上限", "调度状态", "操作"),
        node_rows,
        "尚未接入雷达节点",
        "node-management-table",
        "node-management-table",
    )
    overview_nodes_table = table(
        "节点运行概况",
        ("节点", "状态", "实例 / 容量", "CPU", "内存", "磁盘", "管理"),
        overview_rows,
        "暂无已接入节点",
        "overview-node-table",
        "overview-node-table",
    )
    activation_headings = ["选择", "卡密", "期限", "状态", "雷达实例 / 地址", "到期时间（UTC+8）", "实时流量", "操作"]
    for column in (1, 2, 3, 4, 5):
        activation_headings[column] = f'<button class="secondary" type="button" data-sort="{column}">{activation_headings[column]}</button>'
    renewal_headings = ["选择", "续费卡密", "期限", "状态", "操作"]
    for column in (1, 2, 3):
        renewal_headings[column] = f'<button class="secondary" type="button" data-sort="{column}">{renewal_headings[column]}</button>'
    activation_table = table("开通卡密与雷达实例", activation_headings, activation_rows, "暂无开通卡密", "license-table", "activation-license-table")
    renewal_table = table("续费卡密", renewal_headings, renewal_rows, "暂无续费卡密", "license-table", "renewal-license-table")
    migrations_table = migration_table(migrations, csrf)
    status_options = "".join(f'<option value="{state}">{label}</option>' for state, label in LICENSE_STATUS.items())
    activation_count = sum(1 for row in licenses if row[3] == "activation")
    renewal_count = len(licenses) - activation_count

    overview_content = f"""
      <div class="page-heading"><div><p class="eyebrow">集群运行</p><h1>运行总览</h1><p class="page-description">节点健康、实例容量与卡密使用情况</p></div><a class="secondary button" href="{admin_home_path}">刷新数据</a></div>
      {notice(message, error)}
      <section class="admin-kpis" aria-label="集群指标">
        <article class="admin-kpi"><span>节点在线</span><strong class="mono">{online}<small> / {len(nodes)}</small></strong></article>
        <article class="admin-kpi"><span>实例占用</span><strong class="mono">{occupied}<small> / {capacity}</small></strong></article>
        <article class="admin-kpi"><span>有效实例</span><strong class="mono">{license_counts.get('valid_instances', 0)}</strong></article>
        <article class="admin-kpi"><span>未使用卡密</span><strong class="mono">{license_counts.get('new', 0)}</strong></article>
      </section>
      <section class="panel data-section">
        <div class="table-toolbar"><div><h2>雷达节点</h2><span class="helper">{len(nodes)} 个节点</span></div><div class="toolbar-actions"><a class="secondary button" href="{page_routes['nodes']}">查看节点</a><a class="button" href="{page_routes['cards']}">生成卡密</a></div></div>
        {overview_nodes_table}
      </section>
      <div class="overview-footer"><span class="state {'good' if online == len(nodes) and nodes else 'warn' if online else 'bad'}">{f'{online} 个节点在线' if online else '当前无在线节点'}</span><a href="{page_routes['enroll']}">接入节点</a>
      </div>
      """

    nodes_content = f"""
      <div class="page-heading"><div><p class="eyebrow">基础设施</p><h1>雷达节点</h1><p class="page-description">节点运行状态、连接地址、资源上限与调度优先级。数值越小，自动调度顺序越靠前</p></div><a class="button" href="{page_routes['enroll']}">接入节点</a></div>
      {notice(message, error)}
      {nodes_table}"""

    enroll_content = f"""
      <div class="page-heading"><div><p class="eyebrow">基础设施</p><h1>接入节点</h1><p class="page-description">配置节点参数并生成一次性安装命令</p></div></div>
      {notice(message, error)}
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
      </form>"""

    cards_content = f"""
      <div class="page-heading"><div><p class="eyebrow">卡密</p><h1>生成卡密</h1><p class="page-description">选择用途与有效期限，批量生成后在对应列表查看和复制</p></div></div>
      {notice(message, error)}
      <form class="panel issue-form" method='post' action='/admin'>{csrf}
        <input type="hidden" name="action" value="generate">
        <div class="issue-layout">
          <div class="issue-controls">
            <fieldset class="issue-kind">
              <legend>卡密用途</legend>
              <label class="issue-kind-option"><input type="radio" name="kind" value="activation" checked><span><strong>开通雷达</strong><small>创建新的雷达实例</small></span></label>
              <label class="issue-kind-option"><input type="radio" name="kind" value="renewal"><span><strong>续费服务</strong><small>延长已有实例期限</small></span></label>
            </fieldset>
            <div class="issue-values">
              <label>生成数量<input name="count" type="number" min="1" max="100" value="1"></label>
              <label>有效天数<input name="days" type="number" min="1" max="3650" value="30"></label>
            </div>
          </div>
          <aside class="issue-format" aria-live="polite">
            <span class="eyebrow">卡密格式</span>
            <code id="card-format-preview">CRE30XX-XXXX-XXXX-XXXX</code>
            <p class="helper">首组标明用途与天数，后三组为随机大写字母和数字</p>
          </aside>
        </div>
        <div class="issue-submit"><button>生成卡密</button><p class="helper">完整卡密会加密保存，可在开通卡密或续费卡密列表复制</p></div>
      </form>"""

    def license_list_content(title, count, cards_table, allow_bulk_migration=False):
        sort_columns = ((1, "卡密"), (2, "期限"), (3, "状态"), (4, "雷达实例"), (5, "到期时间")) if allow_bulk_migration else ((1, "卡密"), (2, "期限"), (3, "状态"))
        sort_options = "".join(f'<option value="{column}">{label}</option>' for column, label in sort_columns)
        mobile_sort = f'''<div class="mobile-license-sort"><label>排序字段<select aria-label="卡密列表排序字段">{sort_options}</select></label><button class="secondary" type="button">切换顺序</button></div>'''
        migration_options = "".join(
            f'<option value="{escape(node["id"], quote=True)}">{escape(node["name"])}</option>'
            for node in nodes if is_healthy(node)
        )
        bulk_migration_controls = f"""<div class="bulk-migration-controls">
              <span class="helper">运行中实例，最多 100 个</span>
              <label>迁移到<select id="bulk-migration-target" name="target_node_id" aria-label="批量迁移目标节点">
                <option value="">选择目标节点</option>{migration_options}
              </select></label>
              <button type="submit" name="action" value="bulk_migrate_instances" class="secondary" data-bulk-action="bulk_migrate_instances">批量迁移</button>
            </div>""" if allow_bulk_migration and migration_options else ""
        return f"""
          <div class="page-heading"><div><p class="eyebrow">卡密管理</p><h1>{title}</h1><p class="page-description">本页 {count} 张{ '，已开通卡密关联雷达实例与到期时间' if title == '开通卡密与实例' else ''}</p></div><a class="secondary button" href="{return_path}">刷新列表</a></div>
          {notice(message, error)}
          <div class="filters" hidden>
            <label>搜索记录<input id="license-search" type="search" placeholder="卡密、节点或连接地址"></label>
            <label>状态<select id="license-status"><option value="">全部状态</option>{status_options}</select></label>
          </div>
          <form id="delete-selected" method="post" action="/admin" hidden>{csrf}
            <label><input id="select-page" type="checkbox"> 全选当前结果</label>
            <button type="submit" name="action" value="delete_selected" class="danger" data-bulk-action="delete_selected" disabled>删除所选</button>
            {bulk_migration_controls}
            <span class="helper" id="license-count" aria-live="polite">显示 {count} 张</span>
          </form>
          {mobile_sort}
          {cards_table}
          <p class="helper" id="no-matches" hidden>没有符合条件的记录</p>"""

    activation_content = f"""
      {license_list_content('开通卡密与实例', activation_count, activation_table, allow_bulk_migration=True)}"""
    renewal_cards_content = f"""
      {license_list_content('续费卡密', renewal_count, renewal_table)}"""

    migrations_content = f"""
      <div class="page-heading"><div><p class="eyebrow">实例调度</p><h1>迁移任务</h1><p class="page-description">节点切换与容器清理任务</p></div><a class="secondary button" href="{page_routes['migrations']}">刷新任务</a></div>
      {notice(message, error)}
      {migrations_table}"""

    renewal_content = f"""
      <div class="page-heading"><div><p class="eyebrow">实例管理</p><h1>续期实例</h1><p class="page-description">输入完整开通卡密，延长它关联的实例服务时间</p></div></div>
      {notice(message, error)}
      <form class="panel renewal-form" method='post' action='{page_routes['renewal']}'>{csrf}
        <div class="form-grid renewal-grid">
          <label>开通卡密<input name="activation_code" autocomplete="off" placeholder="输入完整开通卡密" required></label>
          <label>续期天数<input name="days" type="number" min="1" max="3650" value="30" required></label>
        </div>
        <div class="form-actions"><button>提交续期</button><p class="helper">有效实例从原到期时间延长，已到期实例从恢复时间起算</p></div>
      </form>"""

    security_content = f"""
      <div class="page-heading"><div><p class="eyebrow">管理员账户</p><h1>账户安全</h1><p class="page-description">更新管理员登录密码</p></div></div>
      {notice(message, error)}
      <form class="panel password-form" method='post' action='/admin'>{csrf}
        <input type="hidden" name="action" value="change_admin_password">
        <div class="form-grid password-grid">
          <label>当前密码<input name="current_password" type="password" autocomplete="current-password" required></label>
          <label>新密码<input name="new_password" type="password" autocomplete="new-password" minlength="12" maxlength="1024" required></label>
          <label>确认新密码<input name="confirm_password" type="password" autocomplete="new-password" minlength="12" maxlength="1024" required></label>
        </div>
        <div class="form-actions"><button>更新密码</button><p class="helper">新密码至少 12 个字符。更新后其他管理员会话将退出。</p></div>
      </form>
      <form class="panel admin-entry-form" method='post' action='/admin'>{csrf}
        <input type="hidden" name="action" value="set_admin_login_path">
        <div><h2>管理员登录入口</h2><p class="helper">当前入口为 <code>{escape(admin_login_path)}</code>。保存新路径后，退出登录时切换；当前会话继续使用当前入口。</p></div>
        <div class="form-grid admin-entry-grid">
          <label>当前密码<input name="current_password" type="password" autocomplete="current-password" required></label>
          <label>退出后启用的登录路径<input name="admin_login_path" type="text" inputmode="url" autocomplete="off" value="{escape(pending_admin_login_path or admin_login_path, quote=True)}" pattern="/[A-Za-z0-9_-]{{5,64}}" minlength="6" maxlength="65" required></label>
        </div>
        <div class="form-actions"><button>保存待生效入口</button><p class="helper">以 / 开头，后接 5–64 位英文字母、数字、连字符或下划线。{f'待生效：{escape(pending_admin_login_path)}，退出后切换。' if pending_admin_login_path else '保存后当前入口保持有效，退出登录时切换。'}</p></div>
      </form>"""

    payment_config = payment_config or {}
    gateway_url = escape(str(payment_config.get("gateway_url", "")), quote=True)
    merchant_id = escape(str(payment_config.get("merchant_id", "")), quote=True)
    epay_version = str(payment_config.get("epay_version", "v1"))
    enabled_checked = " checked" if payment_config.get("enabled") else ""
    renewal_price = escape(str(payment_config.get("renewal_price", "45.00")), quote=True)
    fee_percent = escape(str(payment_config.get("fee_percent", "0.00")), quote=True)
    fee_fixed = escape(str(payment_config.get("fee_fixed", "0.00")), quote=True)
    request_timeout = escape(str(payment_config.get("request_timeout_seconds", "30")), quote=True)
    notify_url = escape(public_url.rstrip("/") + "/payments/epay/notify", quote=True)
    return_url = escape(public_url.rstrip("/") + "/payments/return", quote=True)
    payment_warning = (
        '<p class="notice alert">当前 PUBLIC_URL 不是 HTTPS 公网入口。易支付平台必须能够访问异步通知地址，WSL 本机地址通常不能接收真实支付回调。</p>'
        if not public_url.startswith("https://") else ""
    )
    order_status_labels = {"pending": "待支付", "fulfilled": "已完成", "failed": "失败", "expired": "已过期"}
    payment_rows = []
    for order_no, kind, days, base_amount, fee_amount, amount, method, status, trade_no, failure_reason, created_at, paid_at, target_license_id in payment_orders:
        product = "实例续期" if target_license_id else ("开通卡密" if kind == "activation" else "续费卡密")
        payment_rows.append(f"""<tr>
          <th scope="row" class="mono" data-label="订单号">{escape(str(order_no))}</th>
          <td data-label="商品">{product} · {int(days)} 天</td>
          <td class="mono" data-label="实付">¥{float(amount):.2f}<small>手续费 ¥{float(fee_amount):.2f}</small></td>
          <td data-label="渠道">易支付 · {"支付宝" if method == "alipay" else "微信"}</td>
          <td data-label="状态"><span class="state {'good' if status == 'fulfilled' else 'warn' if status == 'pending' else 'bad'}">{escape(order_status_labels.get(status, str(status)))}</span>{f'<small>{escape(str(failure_reason))}</small>' if failure_reason else ''}</td>
          <td class="mono" data-label="支付流水">{escape(str(trade_no or "—"))}</td>
          <td data-label="创建时间">{escape(display_time(str(created_at)))}</td>
        </tr>""")
    payments_table = table("最近支付订单", ("订单号", "商品", "实付", "渠道", "状态", "支付流水", "创建时间"), payment_rows, "暂无支付订单", "payment-order-table", "payment-order-table")
    version_options = "".join(
        f'<option value="{version}"{" selected" if version == epay_version else ""}>{version.upper()}</option>'
        for version in ("v1", "v2")
    )
    merchant_key_hint = "已保存，留空则保留当前密钥" if payment_config.get("has_merchant_key") else "粘贴易支付商户密钥"
    private_key_hint = "已保存，留空则保留当前私钥" if payment_config.get("has_private_key") else "粘贴 RSA 商户私钥 PEM"
    platform_key_hint = "已保存，留空则保留当前公钥" if payment_config.get("has_platform_public_key") else "粘贴 RSA 平台公钥 PEM"
    payments_content = f"""
      <div class="page-heading"><div><p class="eyebrow">收款与订单</p><h1>支付管理</h1><p class="page-description">配置易支付、套餐价格和用户承担的手续费，并查看付款记录</p></div><a class="secondary button" href="{page_routes['payments']}">刷新数据</a></div>
      {notice(message, error)}
      {payment_warning}
      <form class="payment-settings-form" method="post" action="/admin">{csrf}
        <input type="hidden" name="action" value="save_payment_settings">
        <div class="payment-settings-grid">
          <section class="panel payment-settings-section payment-channel-section">
            <header class="payment-section-heading"><div><p class="eyebrow">渠道连接</p><h2>易支付</h2><p class="helper">配置网关和商户，支持 v1 与 v2 签名</p></div><label class="payment-enable"><input type="checkbox" name="enabled" value="1"{enabled_checked}> 启用在线续期</label></header>
            <div class="form-grid payment-channel-fields">
              <label>网关地址<input type="url" name="gateway_url" value="{gateway_url}" placeholder="https://pay.example.com"></label>
              <label>商户号<input name="merchant_id" value="{merchant_id}" autocomplete="off"></label>
              <label>接口版本<select name="epay_version">{version_options}</select></label>
            </div>
          </section>
          <section class="panel payment-settings-section">
            <header class="payment-section-heading"><div><p class="eyebrow">续期套餐</p><h2>30 天在线续期</h2><p class="helper">客户付款后直接延长实例到期时间</p></div></header>
            <div class="form-grid payment-price-fields">
              <label>服务价格（CNY）<input type="number" name="renewal_price" min="0.01" max="100000" step="0.01" value="{renewal_price}" required></label>
              <label>手续费比例（%）<input type="number" name="fee_percent" min="0" max="100" step="0.01" value="{fee_percent}" required></label>
              <label>固定手续费（CNY）<input type="number" name="fee_fixed" min="0" max="100000" step="0.01" value="{fee_fixed}" required></label>
              <label>请求超时（秒）<input type="number" name="request_timeout_seconds" min="5" max="120" step="1" value="{request_timeout}" required></label>
            </div>
          </section>
          <section class="panel payment-settings-section payment-callback-section">
            <header class="payment-section-heading"><div><p class="eyebrow">网关回调</p><h2>回调地址</h2><p class="helper">在易支付平台配置异步通知地址</p></div></header>
            <div class="form-grid payment-callback-fields">
              <label>异步通知<input class="mono" readonly value="{notify_url}"></label>
              <label>同步返回<input class="mono" readonly value="{return_url}"></label>
            </div>
          </section>
          <details class="panel payment-key-section">
            <summary>签名密钥 <span class="helper">保存后不会再次显示，空白表示保留现有密钥</span></summary>
            <div class="form-grid payment-key-fields">
              <label>v1 商户密钥<input type="password" name="merchant_key" autocomplete="new-password" placeholder="{escape(merchant_key_hint, quote=True)}"></label>
              <label>v2 商户私钥<textarea name="private_key" rows="4" autocomplete="off" placeholder="{escape(private_key_hint, quote=True)}"></textarea></label>
              <label>v2 平台公钥<textarea name="platform_public_key" rows="4" autocomplete="off" placeholder="{escape(platform_key_hint, quote=True)}"></textarea></label>
            </div>
          </details>
        </div>
        <div class="form-actions payment-save-actions"><button>保存支付设置</button><p class="helper">服务价格与手续费会在客户确认付款前分别展示。</p></div>
      </form>
      <section class="panel data-section"><div class="table-toolbar"><div><h2>最近支付订单</h2><span class="helper">最近 {len(payment_orders)} 笔</span></div></div>{payments_table}</section>"""

    page_content = {
        "overview": overview_content,
        "nodes": nodes_content,
        "enroll": enroll_content,
        "cards": cards_content,
        "licenses": activation_content,
        "renewal-cards": renewal_cards_content,
        "migrations": migrations_content,
        "renewal": renewal_content,
        "security": security_content,
        "payments": payments_content,
    }[view]
    page_titles = {
        "overview": "运行总览",
        "nodes": "雷达节点",
        "enroll": "接入节点",
        "cards": "生成卡密",
        "licenses": "开通卡密",
        "renewal-cards": "续费卡密",
        "migrations": "迁移任务",
        "renewal": "续期实例",
        "security": "账户安全",
        "payments": "支付管理",
    }
    nav_groups = (
        ("工作区", (("overview", "运行总览"),)),
        ("基础设施", (("nodes", "雷达节点"), ("enroll", "接入节点"))),
        ("卡密管理", (("cards", "生成卡密"), ("licenses", "开通卡密"), ("renewal-cards", "续费卡密"))),
        ("实例运营", (("renewal", "续期实例"), ("migrations", "迁移任务"))),
        ("系统", (("payments", "支付管理"), ("security", "账户安全"))),
    )
    nav = "".join(
        f'<section class="nav-group"><p class="sidebar-label">{group_label}</p><nav aria-label="{group_label}">' +
        "".join(
            f'<a href="{page_routes[key]}"' + (' aria-current="page"' if key == view else "") + f'>{label}</a>'
            for key, label in links
        ) + "</nav></section>"
        for group_label, links in nav_groups
    )
    tab_groups = {
        "overview": (("overview", "总览"), ("nodes", "节点"), ("licenses", "卡密与实例"), ("migrations", "迁移任务")),
        "nodes": (("nodes", "雷达节点"), ("enroll", "接入节点")),
        "enroll": (("nodes", "雷达节点"), ("enroll", "接入节点")),
        "cards": (("cards", "生成卡密"), ("licenses", "开通卡密"), ("renewal-cards", "续费卡密")),
        "licenses": (("cards", "生成卡密"), ("licenses", "开通卡密"), ("renewal-cards", "续费卡密")),
        "renewal-cards": (("cards", "生成卡密"), ("licenses", "开通卡密"), ("renewal-cards", "续费卡密")),
    }
    tabs = tab_groups.get(view, ())
    page_tabs = "".join(
        f'<a href="{page_routes[key]}"' + (' aria-current="page"' if key == view else "") + f'>{label}</a>'
        for key, label in tabs
    )
    page_tabs = f'<nav class="page-tabs" aria-label="相关页面">{page_tabs}</nav>' if page_tabs else ""
    breadcrumb_sections = {
        "overview": "工作区", "nodes": "基础设施", "enroll": "基础设施",
        "cards": "卡密管理", "licenses": "卡密管理", "renewal-cards": "卡密管理",
        "migrations": "实例运营", "renewal": "实例运营", "security": "系统", "payments": "系统",
    }
    rendered_page = document("集群控制台", f"""
    <div class="console">
      <aside class="sidebar">
        <a class="brand brand-link" href="{admin_home_path}"><span class="brand-mark" aria-hidden="true"></span><span>云汐雷达 Yunsea</span></a>
        <details class="mobile-navigation">
          <summary>菜单</summary>
          <div class="mobile-navigation-panel"><div class="sidebar-navigation">{nav}</div></div>
        </details>
        <p class="sidebar-kicker">ADMIN PANEL</p>
        <div class="sidebar-navigation">{nav}</div>
      </aside>
      <div class="workspace">
        <header class="topbar">
          <div class="topbar-context"><strong>ADMIN PANEL</strong><span>云汐雷达 Yunsea 集群</span></div>
          <div class="profile-menu">
            <button class="profile-trigger" type="button" aria-haspopup="true" aria-expanded="false" aria-controls="profile-dropdown">
              <span class="profile-avatar" aria-hidden="true">管</span><span>管理员</span>
              <svg viewBox="0 0 16 16" aria-hidden="true"><path d="m4 6 4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
            </button>
            <div class="profile-dropdown" id="profile-dropdown">
              <p class="profile-dropdown-label">管理员账户</p>
              <a href="{page_routes['security']}">账户安全</a>
              <form method="post" action="/admin/logout">{csrf}<button class="profile-logout" type="submit">退出登录</button></form>
            </div>
          </div>
        </header>
        <main class="workspace-body" id="admin-page-{view}">
          <nav class="admin-breadcrumb" aria-label="当前位置"><a href="{admin_home_path}">控制台</a><span class="breadcrumb-separator" aria-hidden="true">›</span><span>{breadcrumb_sections[view]}</span><span class="breadcrumb-separator" aria-hidden="true">›</span><strong aria-current="page">{page_titles[view]}</strong></nav>
          {page_tabs}
          {page_content}
        </main>
      </div>
    </div>""")
    for route_view, route_path in page_routes.items():
        rendered_page = rendered_page.replace(
            f'href="{ADMIN_PAGE_PATHS[route_view]}"',
            f'href="{escape(route_path, quote=True)}"',
        )
    rendered_page = rendered_page.replace("action='/admin/renew'", f"action='{page_routes['renewal']}'")
    rendered_page = rendered_page.replace('action="/admin/renew"', f'action="{escape(page_routes["renewal"], quote=True)}"')
    rendered_page = rendered_page.replace("action='/admin/logout'", f"action='{page_routes['overview']}/logout'")
    rendered_page = rendered_page.replace('action="/admin/logout"', f'action="{escape(page_routes["overview"] + "/logout", quote=True)}"')
    rendered_page = rendered_page.replace("action='/admin'", f"action='{page_routes['overview']}'")
    rendered_page = rendered_page.replace('action="/admin"', f'action="{escape(page_routes["overview"], quote=True)}"')
    rendered_page = rendered_page.replace("/admin/traffic", page_routes["overview"] + "/traffic")
    return rendered_page


def migration_table(migrations, csrf):
    stages = {"prepare": "创建并检查目标", "cleanup": "清理旧容器", "cancel": "撤销目标容器"}
    states = {"pending": "等待执行", "running": "执行中", "cleanup": "等待清理", "needs_attention": "需重试",
              "succeeded": "已完成", "cancelled": "已取消", "interrupted": "旧版任务已中断", "failed": "失败"}
    rows = []
    for job_id, instance_id, source, target, phase, status, attempts, created, source_port, target_port, result_message, error_message in migrations:
        retry = ""
        if status == "needs_attention":
            if phase == "cleanup":
                retry = f"""<form method='post' action='/admin'>{csrf}
                <input type="hidden" name="action" value="confirm_manual_migration_cleanup">
                <input type="hidden" name="job_id" value="{escape(job_id)}">
                <button class="secondary" data-confirm="此操作不会访问旧节点。请先确认旧服务器上的原容器已停止并删除，否则新旧两个雷达会同时运行。确认旧容器已手动清理？">确认旧容器已清理</button></form>"""
            else:
                retry = f"""<form method='post' action='/admin'>{csrf}
                <input type="hidden" name="action" value="retry_migration">
                <input type="hidden" name="job_id" value="{escape(job_id)}">
                <button class="secondary">重试迁移</button></form>"""
        result = escape(result_message or "")
        if source_port is not None and target_port is not None and source_port != target_port:
            result += f'<br><span class="state warn">端口已更换：{source_port} → {target_port}</span>'
        if error_message:
            result += f'<small class="migration-error">最近错误：{escape(error_message)}</small>'
        rows.append(f"""<tr><th scope="row" class="mono" data-label="任务" title="{escape(job_id)}">{escape(job_id[:12])}</th>
            <td class="mono" data-label="实例">{escape(instance_id or '—')}</td><td data-label="节点">{escape(source or '—')} → {escape(target or '—')}</td>
            <td data-label="阶段">{stages.get(phase, '—')}</td><td data-label="状态">{states.get(status, '—')}</td><td data-label="失败次数">{attempts}</td>
            <td data-label="提交时间（UTC+8）">{escape(display_time(created))}</td><td data-label="迁移结果">{result or '—'}</td><td data-label="操作">{retry}</td></tr>""")
    return table("迁移任务", ("任务", "实例", "节点", "阶段", "状态", "失败次数", "提交时间（UTC+8）", "迁移结果", "操作"), rows, "暂无迁移任务", "migration-table")


SCRIPT = """<script>
const profileMenu = document.querySelector('.profile-menu');
if (profileMenu) {
  const trigger = profileMenu.querySelector('.profile-trigger');
  const setExpanded = expanded => trigger.setAttribute('aria-expanded', String(expanded));
  trigger.addEventListener('click', () => {
    const open = profileMenu.classList.toggle('is-open');
    profileMenu.classList.toggle('is-dismissed', !open);
    setExpanded(open);
  });
  profileMenu.addEventListener('mouseenter', () => {
    profileMenu.classList.remove('is-dismissed');
    setExpanded(true);
  });
  profileMenu.addEventListener('mouseleave', () => {
    if (!profileMenu.classList.contains('is-open')) setExpanded(false);
  });
  profileMenu.addEventListener('focusin', () => {
    profileMenu.classList.remove('is-dismissed');
    setExpanded(true);
  });
  profileMenu.addEventListener('focusout', event => {
    if (!profileMenu.contains(event.relatedTarget) && !profileMenu.classList.contains('is-open')) setExpanded(false);
  });
  document.addEventListener('click', event => {
    if (!profileMenu.contains(event.target)) {
      profileMenu.classList.remove('is-open');
      profileMenu.classList.add('is-dismissed');
      setExpanded(false);
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape' && profileMenu.classList.contains('is-open')) {
      profileMenu.classList.remove('is-open');
      profileMenu.classList.add('is-dismissed');
      setExpanded(false);
      trigger.focus();
    }
  });
}

document.addEventListener('click', event => {
  const button = event.target.closest('[data-confirm]');
  if (button && !confirm(button.dataset.confirm)) event.preventDefault();
});

const cardFormatPreview = document.querySelector('#card-format-preview');
if (cardFormatPreview) {
  const form = cardFormatPreview.closest('form');
  const updateCardFormat = () => {
    const kind = form.querySelector('input[name="kind"]:checked').value;
    const days = form.querySelector('input[name="days"]').value || '30';
    const marker = kind === 'renewal' ? 'REN' : 'CRE';
    const firstGroup = (marker + days).padEnd(7, 'X').slice(0, 7);
    cardFormatPreview.textContent = firstGroup + '-XXXX-XXXX-XXXX';
  };
  form.addEventListener('input', updateCardFormat);
  form.addEventListener('change', updateCardFormat);
  updateCardFormat();
}

const renewalPreview = document.querySelector('#renewal-preview');
if (renewalPreview) {
  const renewalInput = document.querySelector('input[name=renewal_code]');
  const daysOutput = document.querySelector('#renewal-preview-days');
  const expiryOutput = document.querySelector('#renewal-preview-expiry');
  const stateOutput = document.querySelector('#renewal-preview-state');
  const helpOutput = document.querySelector('#renewal-preview-help');
  const pad = value => String(value).padStart(2, '0');
  const formatShanghai = value => {
    const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).formatToParts(value).map(item => [item.type, item.value]));
    return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
  };
  const cardDays = value => {
    const firstGroup = value.trim().toUpperCase().split('-')[0] || '';
    if (!firstGroup.startsWith('REN') || firstGroup.length !== 7) return null;
    const digits = firstGroup.slice(3).match(/^\\d+/)?.[0];
    const days = Number(digits);
    return Number.isInteger(days) && days >= 1 && days <= 3650 ? days : null;
  };
  const updateRenewalPreview = () => {
    const days = cardDays(renewalInput.value);
    if (!days) {
      daysOutput.textContent = '—';
      expiryOutput.textContent = '输入卡密后计算';
      stateOutput.textContent = renewalInput.value.trim() ? '格式待确认' : '等待输入续期卡密';
      helpOutput.textContent = '续期卡密格式为 REN 开头，最终有效期以服务器验证结果为准。';
      return;
    }
    const original = new Date(renewalPreview.dataset.originalExpiry);
    const now = new Date();
    const base = Number.isNaN(original.getTime()) || original <= now ? now : original;
    daysOutput.textContent = `已识别 1 张 · +${days} 天`;
    expiryOutput.textContent = formatShanghai(new Date(base.getTime() + days * 86400000));
    stateOutput.textContent = '可提交验证';
    helpOutput.textContent = '预览按当前有效期计算，过期实例按当前时间计算。';
  };
  renewalInput.addEventListener('input', updateRenewalPreview);
  updateRenewalPreview();
}

const redeemCodes = document.querySelector('#redeem-codes');
const redeemCodeMeta = document.querySelector('#redeem-code-meta');
if (redeemCodes && redeemCodeMeta) {
  const isActivationCode = value => {
    const groups = value.trim().toUpperCase().split('-');
    if (groups.length !== 4 || groups[0].length !== 7
      || !/^CRE\\d{1,4}[A-Z0-9]*$/.test(groups[0])
      || !groups.slice(1).every(group => /^[A-Z0-9]{4}$/.test(group))) return false;
    const days = Number(groups[0].slice(3).match(/^\\d+/)?.[0]);
    return Number.isInteger(days) && days >= 1 && days <= 3650;
  };
  const updateRedeemCodeMeta = () => {
    const lines = redeemCodes.value.split(String.fromCharCode(10)).map(line => line.trim()).filter(Boolean);
    const valid = lines.filter(isActivationCode).length;
    redeemCodeMeta.textContent = `已输入 ${lines.length} 行 · 有效 ${valid} 张`;
  };
  redeemCodes.addEventListener('input', updateRedeemCodeMeta);
  updateRedeemCodeMeta();
}

const search = document.querySelector('#license-search');
if (search) {
  const status = document.querySelector('#license-status');
  const tables = [...document.querySelectorAll('.license-table')];
  const rows = tables.flatMap(table => [...table.querySelectorAll('tr[data-status]')]);
  const bulk = document.querySelector('#delete-selected');
  const selectPage = document.querySelector('#select-page');
  const migrationTarget = document.querySelector('#bulk-migration-target');
  const boxes = rows.flatMap(row => [...row.querySelectorAll('input[name=license_ids]')]);
  const visibleBoxes = () => boxes.filter(box => !box.closest('tr').hidden);
  function syncSelection() {
    const visible = visibleBoxes();
    const selected = boxes.filter(box => box.checked);
    const count = selected.length;
    selectPage.disabled = !visible.length;
    selectPage.checked = count > 0 && count === visible.length;
    selectPage.indeterminate = count > 0 && count < visible.length;
    bulk.querySelectorAll('[data-bulk-action]').forEach(button => {
      button.disabled = !count || (button.dataset.bulkAction === 'bulk_migrate_instances' && count > 100);
    });
    if (migrationTarget) {
      const sourceNodes = new Set(selected.map(box => box.closest('tr').dataset.nodeId).filter(Boolean));
      for (const option of migrationTarget.options) option.disabled = option.value && sourceNodes.has(option.value);
      if (migrationTarget.selectedOptions[0]?.disabled) migrationTarget.value = '';
    }
  }
  if (rows.length) bulk.hidden = false;
  selectPage.addEventListener('change', () => {
    visibleBoxes().forEach(box => box.checked = selectPage.checked);
    syncSelection();
  });
  boxes.forEach(box => box.addEventListener('change', syncSelection));
  bulk.addEventListener('submit', event => {
    const action = event.submitter?.value || 'delete_selected';
    if (action === 'bulk_migrate_instances') {
      const selected = boxes.filter(box => box.checked);
      const invalidSelection = selected.some(box => {
        const row = box.closest('tr');
        return row.dataset.status !== 'used' || row.dataset.instanceState !== 'active' || !row.dataset.nodeId;
      });
      if (invalidSelection) {
        event.preventDefault();
        window.alert('批量迁移仅支持已开通且运行中的实例，请取消未使用、暂停或过期卡密。');
        return;
      }
      if (!migrationTarget.value) {
        event.preventDefault();
        window.alert('请选择目标节点。');
        migrationTarget.focus();
        return;
      }
      const targetName = migrationTarget.selectedOptions[0].textContent;
      if (!confirm(`将 ${selected.length} 个实例迁移到「${targetName}」。每个实例会生成独立任务，新容器启动后再清理旧容器。继续？`)) event.preventDefault();
      return;
    }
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
  for (const button of document.querySelectorAll('.license-table [data-sort]')) {
    button.addEventListener('click', () => {
      const table = button.closest('table');
      const tableRows = [...table.querySelectorAll('tbody tr[data-status]')];
      if (!tableRows.length) return;
      const column = Number(button.dataset.sort);
      const heading = button.closest('th');
      const ascending = heading.getAttribute('aria-sort') !== 'ascending';
      table.querySelectorAll('[data-sort]').forEach(item => item.closest('th').removeAttribute('aria-sort'));
      heading.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
      const body = table.tBodies[0];
      tableRows.sort((a, b) => a.cells[column].textContent.trim().localeCompare(
        b.cells[column].textContent.trim(), 'zh-CN', {numeric: true},
      ) * (ascending ? 1 : -1));
      body.append(...tableRows);
    });
  }
  for (const toolbar of document.querySelectorAll('.mobile-license-sort')) {
    toolbar.querySelector('button').addEventListener('click', () => {
      const column = toolbar.querySelector('select').value;
      const table = toolbar.nextElementSibling?.querySelector('table.license-table');
      table?.querySelector(`[data-sort="${column}"]`)?.click();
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
      if (response.status === 403) {
        const entry = document.querySelector('.sidebar .brand-link');
        if (entry) window.location.assign(entry.href);
        return;
      }
      if (!response.ok) throw new Error();
      const traffic = await response.json();
      for (const cell of trafficRows) {
        const sample = traffic[cell.dataset.instanceTraffic];
        const rate = value => value == null ? '—' : size(value, '/s');
        cell.textContent = sample ? '↑ ' + rate(sample.up) + ' · ↓ ' + rate(sample.down) : '暂无近期采样';
        cell.title = cell.textContent;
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
  let nodeRefreshTimer = null;
  let refreshingNodes = false;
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
  const nodeRecommendationLoad = node => nodePercentage(node) ?? Infinity;
  const nodePriority = node => {
    const priority = Number(node.priority);
    return Number.isInteger(priority) && priority > 0 ? priority : 1;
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
    const bandwidthLimit = value.bandwidth_mbps == null ? '—' : Number(value.bandwidth_mbps) + ' Mbps';
    if (value.id) {
      option.dataset.nodeId = value.id;
      option.dataset.nodePriority = String(nodePriority(value));
      option.dataset.bandwidthPercent = percentage == null ? '' : percentage.toFixed(1);
      option.dataset.bandwidthOverloaded = String(overloaded);
      option.dataset.bandwidthLimit = bandwidthLimit;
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
      values.append(bandwidth);
      content.append(values);
    } else {
      const hint = document.createElement('small');
      hint.className = 'node-auto-help';
      hint.textContent = '根据访问网络和节点负载分配';
      content.append(hint);
    }
    option.append(content);
    return option;
  }
  async function refreshRedeemNodes() {
    if (refreshingNodes) return;
    refreshingNodes = true;
    refreshButton.disabled = true;
    try {
      const response = await fetch('/api/redeem-nodes', {cache: 'no-store'});
      if (!response.ok) throw new Error('Node availability unavailable');
      const data = await response.json();
      const nodes = Array.isArray(data.nodes) ? data.nodes : [];
      nodes.sort((left, right) => nodePriority(left) - nodePriority(right)
        || nodeRecommendationLoad(left) - nodeRecommendationLoad(right));
      const recommendedId = nodes[0]?.id;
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
      const nodeCount = document.querySelector('#redeem-node-count');
      if (nodeCount) nodeCount.textContent = String(nodes.length);
      nodeRefreshStatus.textContent = nodes.length ? '实时资源每 30 秒刷新' : '当前没有可用节点';
    } catch {
      nodeRefreshStatus.textContent = '节点信息暂时无法刷新，稍后重试';
    } finally {
      refreshingNodes = false;
      refreshButton.disabled = false;
      clearTimeout(nodeRefreshTimer);
      nodeRefreshTimer = setTimeout(refreshRedeemNodes, 30000);
    }
  }
  refreshButton.addEventListener('click', refreshRedeemNodes);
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
