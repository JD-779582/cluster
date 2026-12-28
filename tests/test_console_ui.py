import unittest

from console_ui import admin_page, customer_page, payment_order_page, payment_shop_page


class CustomerPageTests(unittest.TestCase):
    def test_payment_admin_page_shows_epay_callback_and_never_renders_secret(self):
        page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={"new": 0},
            is_healthy=lambda node: False, csrf_token="csrf", message="", error=False,
            view="payments",
            payment_config={
                "enabled": True, "gateway_url": "https://pay.example.test", "merchant_id": "merchant-1",
                "epay_version": "v1", "merchant_key": "do-not-render-this", "has_merchant_key": True,
                "activation_price": "45.00", "renewal_price": "40.00",
                "fee_percent": "2.00", "fee_fixed": "0.30",
            },
            payment_orders=[(
                "order-1", "renewal", 30, 40, 1.20, 41.50, "wxpay", "failed", "", "wxpay disabled", "2026-12-20T00:00:00+00:00", None, "license-1",
            )],
            public_url="https://panel.example.test",
        )

        self.assertIn("支付设置", page)
        self.assertIn("支付订单", page)
        self.assertIn("https://panel.example.test/payments/epay/notify", page)
        self.assertIn("https://panel.example.test/payments/return", page)
        self.assertIn('value="save_payment_settings"', page)
        self.assertIn("merchant-1", page)
        self.assertIn('name="fee_percent"', page)
        self.assertIn('name="fee_fixed"', page)
        self.assertIn("手续费", page)
        self.assertIn("payment-settings-grid", page)
        self.assertNotIn("order-1", page)
        self.assertNotIn("最近支付订单", page)
        self.assertNotIn('name="activation_price"', page)
        self.assertNotIn("do-not-render-this", page)

    def test_payment_orders_have_a_separate_custom_admin_page(self):
        page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={"new": 0},
            is_healthy=lambda node: False, csrf_token="csrf", message="", error=False,
            view="payment-orders", admin_login_path="/Yunsea",
            payment_config={"enabled": True, "gateway_url": "https://pay.example.test", "merchant_id": "merchant-1"},
            payment_orders=[(
                "order-1", "renewal", 30, 40, 1.20, 41.50, "wxpay", "pending", "trade-1", "", "2026-12-20T00:00:00+00:00", None, "license-1",
            )],
            public_url="https://panel.example.test",
        )

        self.assertIn("支付订单", page)
        self.assertIn("实例续期 · 30 天", page)
        self.assertIn("¥41.50", page)
        self.assertIn("待支付", page)
        self.assertIn("trade-1", page)
        self.assertIn("payment-order-metrics", page)
        self.assertIn('href="/Yunsea/payments"', page)
        self.assertNotIn('name="gateway_url"', page)

    def test_payment_shop_is_direct_instance_renewal_with_horizontal_payment_cards(self):
        page = payment_shop_page(settings={"enabled": False, "test_mode": True, "renewal_price": "45.00", "fee_percent": "2.00", "fee_fixed": "0.30"})

        self.assertIn("本地模拟付款", page)
        self.assertIn("不会扣款", page)
        self.assertIn('name="activation_code"', page)
        self.assertIn('name="method" value="alipay"', page)
        self.assertIn('name="method" value="wxpay"', page)
        self.assertIn("payment-method-options", page)
        self.assertNotIn('name="kind" value=', page)
        self.assertIn("¥45.00", page)
        self.assertIn("手续费 ¥1.20", page)
        self.assertIn("应付 ¥46.20", page)
        self.assertNotIn('name="method" required disabled', page)
        self.assertIn("模拟在线续期", page)
        self.assertIn('action="/renew/pay"', page)
        self.assertNotIn("管理员登录", page)

        live_page = payment_shop_page(settings={"enabled": False, "test_mode": False})
        self.assertIn('name="method" value="alipay" checked required disabled', live_page)
        self.assertIn("在线支付暂未开放", live_page)
        self.assertNotIn("模拟在线续期", live_page)

    def test_payment_order_page_offers_local_simulation_only_when_requested(self):
        order = {
            "order_no": "a" * 32,
            "kind": "activation",
            "kind_label": "开通卡密",
            "days": 30,
            "amount": 45,
            "status": "pending",
        }

        live_page = payment_order_page(order)
        test_page = payment_order_page(order, test_mode=True)

        self.assertNotIn("模拟付款成功", live_page)
        self.assertIn("模拟付款成功", test_page)
        self.assertIn("action=\"/payments/test/confirm\"", test_page)

    def test_wechat_checkout_explains_qr_scan_and_amount(self):
        page = payment_order_page({
            "order_no": "b" * 32,
            "kind": "renewal",
            "kind_label": "雷达在线续期",
            "days": 30,
            "base_amount": 45,
            "fee_amount": 1.2,
            "amount": 46.2,
            "status": "pending",
            "method": "wxpay",
        }, qr_svg="PHN2Zz48L3N2Zz4=", payment_method="wxpay")

        self.assertIn("微信扫码支付", page)
        self.assertIn("打开微信，扫一扫下方二维码", page)
        self.assertIn("¥46.20", page)
        self.assertIn("我已完成支付，检查状态", page)
        self.assertIn("本页每 5 秒自动检查付款状态", page)

    def test_payment_renewal_result_shows_instance_expiry_without_card(self):
        page = payment_order_page({
            "order_no": "c" * 32,
            "kind": "renewal",
            "kind_label": "雷达在线续期",
            "days": 30,
            "amount": 45,
            "status": "fulfilled",
            "target_license_id": "license-1",
            "address": "radar.example.test:21559",
            "expires_at": "2027-01-20T12:00:00+00:00",
        })

        self.assertIn("续期已完成", page)
        self.assertIn("radar.example.test:21559", page)
        self.assertIn("新到期时间", page)
        self.assertNotIn("卡密已生成", page)

    def test_payment_order_result_displays_card_after_callback_fulfills_order(self):
        page = payment_order_page({
            "order_no": "a" * 32,
            "kind": "activation",
            "kind_label": "开通卡密",
            "days": 30,
            "amount": 45,
            "base_amount": 44,
            "fee_amount": 1,
            "status": "fulfilled",
        }, "CRE30AB-AAAA-BBBB-CCCC")

        self.assertIn("支付完成", page)
        self.assertIn("CRE30AB-AAAA-BBBB-CCCC", page)
        self.assertIn('data-copy="payment-code"', page)
        self.assertIn("前往开通雷达", page)
        self.assertIn("手续费 ¥1.00", page)

    def test_redeem_page_renders_safe_node_choices_and_live_rate_labels(self):
        page = customer_page(
            "redeem",
            "",
            (),
            False,
            node_options=[{
                "id": 'node"1',
                "name": "<img src=x onerror=alert(1)>",
                "address": "radar.example.test",
                "public_ip": "198.51.100.10",
                "api_url": "http://10.0.0.2:8081",
                "active_instances": 4,
                "capacity": 20,
                "upload_bytes_per_second": 1024,
                "download_bytes_per_second": None,
                "priority": 2,
            }, {
                "id": "node-b",
                "name": "tokyo.node.example.test",
                "address": "node.example.test",
                "active_instances": 2,
                "capacity": 10,
                "bandwidth_mbps": 100,
                "bandwidth_percent": 35.0,
                "memory_usage": 21.0,
                "upload_bytes_per_second": 100000,
                "download_bytes_per_second": 200000,
                "priority": 1,
            }],
        )

        self.assertIn('name="node_id" value="" checked', page)
        self.assertIn('value="node&quot;1"', page)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page)
        self.assertNotIn("<img src=x onerror=alert(1)>", page)
        self.assertNotIn("radar.example.test", page)
        self.assertNotIn("198.51.100.10", page)
        self.assertNotIn("10.0.0.2", page)
        self.assertNotIn("tokyo.node.example.test", page)
        self.assertNotIn("node.example.test", page)
        self.assertIn("100 Mbps", page)
        self.assertIn("35.0%", page)
        self.assertNotIn("21%", page)
        self.assertNotIn("4 / 20", page)
        self.assertNotIn("1.0 KiB/s", page)
        self.assertNotIn("内存", page)
        self.assertIn("采样中", page)
        self.assertIn("带宽信息每 30 秒刷新", page)
        self.assertIn("setTimeout(refreshRedeemNodes, 30000)", page)
        self.assertIn("自动模式优先选择数字较小的节点", page)
        self.assertIn('data-node-priority="1"', page)
        self.assertIn('data-node-priority="2"', page)
        self.assertLess(page.index('data-node-id="node-b"'), page.index('data-node-id="node&quot;1"'))

    def test_redeem_page_keeps_card_lookup_available_without_nodes(self):
        page = customer_page("redeem", "", (), False)

        self.assertIn("暂时没有在线且有容量的节点", page)
        self.assertIn('name="codes"', page)
        self.assertIn("验证并开通", page)
        self.assertIn('class="redeem-layout"', page)
        self.assertIn('class="redeem-code-panel"', page)
        self.assertNotIn('id="node-summary"', page)

    def test_admin_node_table_keeps_node_controls_and_metrics(self):
        page = admin_page(
            nodes=[{
                "id": "node-a",
                "name": "东京",
                "public_host": "radar.example.test",
                "public_ip": "198.51.100.10",
                "state": "online",
                "enabled": True,
                "active_instances": 4,
                "capacity": 20,
                "last_seen": "2026-12-16T10:00:00+00:00",
                "api_ok": True,
                "cpu_usage": 18.5,
                "memory_usage": 42.0,
                "disk_usage": 31.0,
                "bandwidth_mbps": 1000,
                "api_url": "https://control.internal",
            }],
            node_counts={},
            licenses=[],
            license_counts={"used": 0, "new": 0},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="nodes",
        )

        self.assertIn('<table id="node-management-table" class="node-management-table">', page)
        self.assertIn("客户连接地址", page)
        self.assertIn('name="public_host"', page)
        self.assertIn('name="bandwidth_mbps"', page)
        self.assertIn('name="priority"', page)
        self.assertIn('data-label="优先级"', page)
        self.assertIn('class="mono node-api-cell node-api-address" title="https://control.internal">https://control.internal</span>', page)
        self.assertNotIn('class="inline-control node-api-form"', page)
        self.assertNotIn("验证并保存", page)
        self.assertIn('name="state"', page)
        self.assertIn("东京", page)
        self.assertIn("18.5%", page)
        self.assertIn('class="state good"', page)
        self.assertIn('class="inline-control node-host-form"', page)
        self.assertIn('title="radar.example.test" value="radar.example.test"', page)
        self.assertIn('class="inline-control node-bandwidth-form"', page)
        self.assertIn('class="inline-control node-state-form"', page)
        self.assertIn('name="action" value="delete_node"', page)
        self.assertIn("不会停止服务器或删除 Docker 容器", page)
        self.assertIn("操作", page)
        self.assertIn('class="mobile-navigation"', page)
        self.assertIn('class="mobile-navigation-panel"', page)
        self.assertIn(".console .node-management-table table {", page)
        self.assertIn("table-layout: fixed;", page)
        self.assertIn(".console .node-management-table .inline-control { display: flex;", page)
        self.assertIn(".console .node-management-table .inline-control button { flex: 0 0 auto; white-space: nowrap; }", page)
        self.assertIn(".console .node-management-table td:nth-child(1) { width: 6%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(2) { width: 4%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(3) { width: 5%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(7) { width: 16%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(8) { width: 13%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(9) { width: 8%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(10) { width: 12%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(11) { width: 12%; }", page)
        self.assertIn(".console .node-management-table td:nth-child(12) { width: 13.5%; }", page)
        self.assertIn(".console .node-management-table .node-api-address { font-size: 12px; white-space: nowrap; }", page)
        self.assertIn(".console .node-management-table td:nth-child(4),", page)
        self.assertIn(".console .node-management-table td:nth-child(6) { white-space: nowrap; }", page)
        self.assertIn(".console .node-management-table .node-host-form input[name=\"public_host\"] { flex: 0 1 180px; }", page)
        self.assertIn(".console .node-management-table .node-priority-form input[name=\"priority\"] { width: 44px; min-width: 42px; flex: 0 1 44px; }", page)
        self.assertIn('>优先级</th>', page)
        self.assertNotIn("优先级（小的优先）", page)
        self.assertIn(".console .node-management-table .node-state-form select { flex: 0 1 145px; }", page)
        self.assertIn(".console .node-management-table .inline-control .bandwidth-input { width: 76px; min-width: 0; flex: 0 0 76px; }", page)
        self.assertIn("@media (max-width: 1350px)", page)
        self.assertIn(".console .node-management-table td::before {", page)
        self.assertIn(".console .mobile-navigation-panel .sidebar-navigation {", page)
        self.assertIn(".console .license-table tr {", page)
        self.assertIn('.console .license-table td[data-label="流量"],', page)
        self.assertIn("#activation-license-table td:nth-child(n) { width: auto; }", page)
        self.assertIn(".console .mobile-license-sort { display: flex;", page)
        self.assertIn(".console .migration-table td::before,", page)
        self.assertIn(".console .overview-node-table td.empty,", page)
        self.assertIn('.console .sidebar {', page)
        self.assertIn('align-content: start;', page)
        self.assertIn('<div class="table-wrap node-management-table-wrap"', page)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", page)
        self.assertNotIn(".console .node-management-table table { min-width: 1420px; }", page)

    def test_admin_pages_have_separate_navigation_and_profile_menu(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[],
            license_counts={"used": 2, "new": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="cards",
        )

        self.assertIn('id="admin-page-cards"', page)
        self.assertIn('href="/admin/licenses"', page)
        self.assertIn('href="/admin/renewal-cards"', page)
        self.assertIn('href="/admin/security"', page)
        self.assertIn('class="profile-menu"', page)
        self.assertIn('aria-expanded="false"', page)
        self.assertIn("账户安全", page)
        self.assertIn("退出登录", page)
        self.assertIn('class="admin-breadcrumb"', page)
        self.assertIn('class="breadcrumb-separator" aria-hidden="true">›</span>', page)
        self.assertIn('<strong aria-current="page">生成卡密</strong>', page)
        self.assertIn('class="page-tabs"', page)
        self.assertIn('class="nav-group"', page)
        self.assertIn("name='return_to' value='/admin/cards'", page)
        self.assertNotIn('id="admin-page-nodes"', page)
        self.assertNotIn('id="admin-page-enroll"', page)
        self.assertIn(".workspace { min-width: 0; }", page)
        self.assertIn(".workspace-body { width: min(100%, 1520px); min-width: 0;", page)

    def test_custom_admin_entry_prefixes_all_admin_pages_and_actions(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[],
            license_counts={"used": 0, "new": 0},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="overview",
            admin_login_path="/Yunsea",
        )

        for route in (
            "/Yunsea", "/Yunsea/nodes", "/Yunsea/enroll", "/Yunsea/cards",
            "/Yunsea/licenses", "/Yunsea/renewal-cards", "/Yunsea/migrations",
            "/Yunsea/renew", "/Yunsea/payments", "/Yunsea/payment-orders",
            "/Yunsea/security", "/Yunsea/traffic", "/Yunsea/logout",
        ):
            self.assertIn(route, page)
        self.assertNotIn('href="/admin/nodes"', page)
        self.assertNotIn('href="/admin/licenses"', page)
        self.assertNotIn("fetch('/admin/traffic'", page)
        self.assertIn('action="/Yunsea/logout"', page)
        self.assertIn("if (response.status === 403)", page)
        self.assertIn("window.location.assign(entry.href)", page)

        nodes_page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={"used": 0, "new": 0},
            is_healthy=lambda node: True, csrf_token="csrf-value", message="", error=False,
            view="nodes", admin_login_path="/Yunsea",
        )
        self.assertIn("name='return_to' value='/Yunsea/nodes'", nodes_page)
        self.assertIn('href="/Yunsea/enroll"', nodes_page)
        cards_page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={"used": 0, "new": 0},
            is_healthy=lambda node: True, csrf_token="csrf-value", message="", error=False,
            view="cards", admin_login_path="/Yunsea",
        )
        self.assertIn("action='/Yunsea'", cards_page)

    def test_admin_renewal_uses_full_activation_card_instead_of_hidden_record_id(self):
        page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={"used": 0, "new": 0},
            is_healthy=lambda node: True, csrf_token="csrf-value", message="", error=False,
            view="renewal",
        )

        self.assertIn("输入完整开通卡密，延长它关联的实例服务时间", page)
        self.assertIn('name="activation_code" autocomplete="off"', page)
        self.assertNotIn('name="license_id"', page)

    def test_card_generation_page_groups_purpose_and_shows_live_format_preview(self):
        page = admin_page(
            nodes=[], node_counts={}, licenses=[], license_counts={},
            is_healthy=lambda node: True, csrf_token="csrf-value", message="", error=False,
            view="cards",
        )

        self.assertIn('class="issue-kind"', page)
        self.assertIn('value="activation" checked', page)
        self.assertIn('value="renewal"', page)
        self.assertIn('id="card-format-preview">CRE30XX-XXXX-XXXX-XXXX', page)
        self.assertIn("firstGroup + '-XXXX-XXXX-XXXX'", page)
        self.assertIn('class="issue-format"', page)

    def test_overview_uses_valid_instances_instead_of_total_used_license_codes(self):
        page = admin_page(
            nodes=[], node_counts=[], licenses=[],
            license_counts={"valid_instances": 1, "new": 2},
            is_healthy=lambda node: True, csrf_token="csrf-value", message="", error=False,
            view="overview",
        )

        self.assertIn('<article class="admin-kpi"><span>有效实例</span><strong class="mono">1</strong></article>', page)
        self.assertIn('<article class="admin-kpi"><span>未使用卡密</span><strong class="mono">2</strong></article>', page)
        self.assertIn(".console .admin-kpis {", page)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr));", page)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", page)
        self.assertIn("background-size: 32px 32px;", page)
        self.assertNotIn("卡密 · 已使用", page)

    def test_customer_login_uses_compact_admin_auth_layout(self):
        page = customer_page("login", "密码不正确", (), True)

        self.assertIn('class="auth-shell"', page)
        self.assertIn('class="auth-card"', page)
        self.assertIn('class="auth-context"', page)
        self.assertIn('class="auth-form-panel"', page)
        self.assertIn("集群控制台", page)
        self.assertIn('name="password"', page)
        self.assertIn('action=\'/admin\'', page)
        self.assertIn("返回用户兑换", page)
        self.assertIn(".auth-header .brand { gap: 8px; color: var(--auth-ink); font-size: 18px; }", page)
        self.assertIn(".auth-context h2 { margin-bottom: 8px; color: #fff; font-size: 26px;", page)
        self.assertIn(".auth-heading h1 { color: var(--auth-ink); font-size: 28px;", page)
        self.assertIn(".auth-form-panel label { gap: 7px; color: #3f4d5c; font-size: 14px; }", page)
        self.assertIn(".auth-form-panel input {", page)
        self.assertIn("font-size: 16px;", page)
        self.assertIn(".auth-context h2 { margin-bottom: 4px; font-size: 21px; }", page)
        self.assertIn(".auth-capabilities li {", page)
        self.assertIn("font-size: 12px;", page)

    def test_customer_redeem_uses_data_dense_service_shell(self):
        page = customer_page("redeem", "", (), False)

        self.assertIn('class="customer-app-shell"', page)
        self.assertIn('class="customer-topbar"', page)
        self.assertIn('class="customer-switch"', page)
        self.assertIn('class="customer-main"', page)
        self.assertIn('class="customer-steps"', page)
        self.assertIn('class="customer-output-guide"', page)
        self.assertIn('class="node-count-inline"', page)
        self.assertIn('id="redeem-code-meta"', page)
        self.assertIn("服务器地址:端口", page)
        self.assertNotIn('class="customer-sidebar"', page)
        self.assertIn("依次选择节点", page)
        self.assertNotIn('href="/renew"', page)
        self.assertIn('href="/renew/pay"', page)
        self.assertNotIn('href="/admin"', page)
        self.assertIn('>开通雷达</a>', page)
        self.assertIn('>在线续期</a>', page)
        self.assertNotIn('name="renewal_code"', page)

    def test_activation_license_list_shows_full_codes_controls_and_no_action_dash(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[
                ("license-active", "CRE30XX", 30, "activation", "used", "node-a", "radar.example.test:24000", "2027-01-01T00:00:00+00:00", 0, 0, "instance-active", "nexoradar-24000", "active", None, "CRE30AA-1111-2222-3333"),
                ("license-paused", "CRE365B", 365, "activation", "used", "node-a", "radar.example.test:24001", "2027-01-01T00:00:00+00:00", 0, 0, "instance-paused", "nexoradar-24001", "paused", None, "CRE365B-AAAA-BBBB-CCCC"),
                ("license-renewal", "REN30CC", 30, "renewal", "new", None, None, None, 0, 0, None, None, None, None, "REN30CC-DDDD-EEEE-FFFF"),
            ],
            license_counts={"used": 2, "new": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertEqual(page.count('name="license_ids"'), 2)
        self.assertIn('id="activation-license-table"', page)
        self.assertIn('id="delete-selected"', page)
        self.assertIn("全选当前结果", page)
        self.assertIn('name="action" value="delete_selected"', page)
        self.assertIn('name="paused" value="1"', page)
        self.assertIn('name="paused" value="0"', page)
        self.assertEqual(page.count('name="action" value="delete_license"'), 2)
        self.assertIn("CRE30AA-1111-2222-3333", page)
        self.assertIn("CRE365B-AAAA-BBBB-CCCC", page)
        self.assertIn('aria-label="复制完整卡密"', page)
        self.assertNotIn("REN30CC-DDDD-EEEE-FFFF", page)
        self.assertNotIn('data-label="操作">—', page)
        self.assertIn('.license-table td[data-label="操作"] { overflow: visible; white-space: nowrap;', page)
        self.assertIn("flex-wrap: nowrap; align-items: center; gap: 3px", page)
        self.assertIn("#activation-license-table { table-layout: fixed; }", page)
        self.assertNotIn("累计 ↑", page)

    def test_renewal_cards_have_an_independent_list(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[
                ("license-renewal", "REN30CC", 30, "renewal", "new", None, None, None, 0, 0, None, None, None, None, "REN30CC-DDDD-EEEE-FFFF"),
            ],
            license_counts={"new": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="renewal-cards",
        )

        self.assertIn('id="renewal-license-table"', page)
        self.assertIn("REN30CC-DDDD-EEEE-FFFF", page)
        self.assertNotIn('id="activation-license-table"', page)
        self.assertNotIn("CRE30", page)
        self.assertEqual(page.count('name="license_ids"'), 1)
        self.assertNotIn('data-label="操作">—', page)

    def test_cleaned_expired_instance_shows_cleanup_state_without_renew_action(self):
        page = admin_page(
            nodes=[{
                "id": "node-a", "name": "节点 A", "api_ok": True, "active_instances": 0,
                "capacity": 100, "cpu_usage": 0, "memory_usage": 0, "disk_usage": 0,
                "state": "online", "enabled": 1, "last_seen": None,
                "public_host": "radar.example.test", "public_ip": "198.51.100.20",
                "api_url": "https://api.example.test", "api_checked_at": None,
                "bandwidth_mbps": 100, "client_cidrs": [],
            }],
            node_counts={},
            licenses=[(
                "expired-license", "CRE30AA", 30, "activation", "expired", "node-a",
                "radar.example.test:24000", "2026-12-15T00:00:00+00:00", 0, 0,
                "expired-instance", "nexoradar-24000", "expired", "2026-12-20T00:00:00+00:00",
                "CRE30AA-1111-2222-3333",
            )],
            license_counts={"expired": 1},
            is_healthy=lambda node: False,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertIn("容器已清理", page)
        self.assertNotIn('name="action" value="extend_instance"', page)
        self.assertIn('name="action" value="delete_license"', page)

    def test_migration_picker_stays_collapsed_in_the_actions_cell(self):
        page = admin_page(
            nodes=[{
                "id": "node-b", "name": "Node B", "active_instances": 0, "capacity": 20,
                "cpu_usage": 0, "memory_usage": 0, "disk_usage": 0,
                "state": "online", "enabled": 1, "last_seen": "2026-12-17T00:00:00+00:00",
                "api_ok": True, "api_checked_at": "2026-12-17T00:00:00+00:00",
                "public_ip": "node-b.example.test", "public_host": "node-b.example.test",
                "api_url": "http://10.0.0.3:8081", "bandwidth_mbps": 100,
                "port_min": 9000, "port_max": 25000, "client_cidrs": [],
            }],
            node_counts={},
            licenses=[
                ("active-license", "CRE30AA", 30, "activation", "used", "node-a", "radar.example.test:24000", "2027-01-01T00:00:00+00:00", 0, 0, "instance-active", "nexoradar-24000", "active", None, "CRE30AA-1111-2222-3333"),
            ],
            license_counts={"used": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertIn('<details class="license-migration">', page)
        self.assertIn('class="mobile-license-sort"', page)
        self.assertIn('<div class="table-wrap license-table-wrap"', page)
        self.assertIn('name="target_node_id"', page)
        self.assertIn(".license-migration-form { position: absolute;", page)
        self.assertIn('id="bulk-migration-target" name="target_node_id"', page)
        self.assertIn('data-bulk-action="bulk_migrate_instances"', page)
        self.assertIn('name="action" value="bulk_migrate_instances"', page)
        self.assertIn("每个实例会生成独立任务", page)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", page)

    def test_activation_cards_page_offers_bulk_extension_for_selected_instances(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[
                ("active-license", "CRE30AA", 30, "activation", "used", "node-a", "radar.example.test:24000", "2027-01-01T00:00:00+00:00", 0, 0, "instance-active", "nexoradar-24000", "active", None, "CRE30AA-1111-2222-3333"),
                ("cleaned-license", "CRE30BB", 30, "activation", "expired", "node-a", "radar.example.test:24001", "2026-12-01T00:00:00+00:00", 0, 0, "instance-cleaned", "nexoradar-24001", "expired", "2026-12-06T00:00:00+00:00", "CRE30BB-1111-2222-3333"),
            ],
            license_counts={"used": 1, "expired": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertIn('id="bulk-extension-days" name="days"', page)
        self.assertIn('data-bulk-action="bulk_extend_instances"', page)
        self.assertIn('name="action" value="bulk_extend_instances"', page)
        self.assertIn('data-container-cleaned="1"', page)
        self.assertIn("批量加时长仅支持有关联且未清理容器的实例", page)

    def test_migration_history_includes_mobile_field_labels(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[],
            license_counts={"new": 0, "used": 0},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="migrations",
            migrations=(("task-123456789", "instance-1", "old-node", "new-node", "prepare", "pending", 0, "2026-12-17T00:00:00+00:00", 23222, 24567, "原端口 23222 在目标节点不可用，已改用端口 24567", "旧节点 API 不可达"),),
        )

        self.assertIn('class="table-wrap migration-table-wrap"', page)
        self.assertIn('data-label="提交时间（UTC+8）"', page)
        self.assertIn('data-label="失败次数"', page)
        self.assertIn('.console .migration-table td[data-label="实例"],', page)
        self.assertIn("原端口 23222 在目标节点不可用，已改用端口 24567", page)
        self.assertIn("端口已更换：23222 → 24567", page)
        self.assertIn("最近错误：旧节点 API 不可达", page)

    def test_unreachable_legacy_instance_offers_record_removal_with_warning(self):
        page = admin_page(
            nodes=[{
                "id": "legacy-node", "name": "旧节点", "public_host": "legacy.example.test",
                "public_ip": "198.51.100.12", "api_url": "http://127.0.0.1:8081", "enabled": 1,
                "state": "online", "last_seen": "2026-12-17T00:00:00+00:00", "api_ok": False,
                "api_checked_at": None, "memory_usage": 10, "disk_usage": 10, "capacity": 100,
                "active_instances": 1, "bandwidth_mbps": 100, "client_cidrs": [],
            }],
            node_counts={"legacy-node": 1},
            licenses=[("legacy-license", "CRE30AA", 30, "activation", "used", "legacy-node", "legacy.example.test:9001", None, 0, 0, "legacy-instance", "nexoradar-9001", "active", None, "CRE30AA-1111-2222-3333")],
            license_counts={"new": 0, "used": 1},
            is_healthy=lambda node: False,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertIn('name="action" value="forget_unreachable_instance"', page)
        self.assertIn("只会从面板移除卡密和实例记录，不会删除旧服务器容器", page)
        self.assertIn("请先在旧服务器停止并删除 nexoradar-9001", page)
        nodes_page = admin_page(
            nodes=[{
                "id": "legacy-node", "name": "旧节点", "public_host": "legacy.example.test",
                "public_ip": "198.51.100.12", "api_url": "http://127.0.0.1:8081", "enabled": 1,
                "state": "online", "last_seen": "2026-12-17T00:00:00+00:00", "api_ok": False,
                "api_checked_at": None, "memory_usage": 10, "disk_usage": 10, "capacity": 100,
                "active_instances": 1, "bandwidth_mbps": 100, "client_cidrs": [],
            }],
            node_counts={"legacy-node": 1}, licenses=[], license_counts={"new": 0},
            is_healthy=lambda node: False, csrf_token="csrf-value", message="", error=False, view="nodes",
        )
        self.assertIn('<small class="node-api-warning">', nodes_page)
        self.assertIn('class="mono node-api-cell node-api-address" title="http://127.0.0.1:8081">http://127.0.0.1:8081</span>', nodes_page)
        self.assertNotIn('class="inline-control node-api-form"', nodes_page)
        self.assertIn("云汐雷达 Yunsea", nodes_page)

    def test_failed_source_cleanup_offers_explicit_manual_completion(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[],
            license_counts={"new": 0, "used": 0},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="migrations",
            migrations=(("migration-123456789", "instance-1", "old-node", "new-node", "cleanup", "needs_attention", 4,
                         "2026-12-17T00:00:00+00:00", 23222, 24567, "原端口 23222 在目标节点不可用，已改用端口 24567", "旧节点 API 不可达"),),
        )

        self.assertIn('name="action" value="confirm_manual_migration_cleanup"', page)
        self.assertIn("旧容器已手动清理", page)
        self.assertIn("端口已更换：23222 → 24567", page)

    def test_empty_node_table_stays_readable_on_mobile(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[],
            license_counts={"new": 0, "used": 0},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="overview",
        )

        self.assertIn('暂无已接入节点', page)
        self.assertIn(".console .overview-node-table td.empty,", page)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", page)
        self.assertIn(".console .mobile-sidebar-header", page)
        self.assertIn('id="mobile-profile-dropdown"', page)
        self.assertIn(".console .topbar { display: none; }", page)

    def test_legacy_card_records_explain_missing_original_code(self):
        page = admin_page(
            nodes=[],
            node_counts={},
            licenses=[
                ("legacy-license", "CRE30XX", 30, "activation", "new", None, None, None, 0, 0, None, None, None, None, None),
            ],
            license_counts={"new": 1},
            is_healthy=lambda node: True,
            csrf_token="csrf-value",
            message="",
            error=False,
            view="licenses",
        )

        self.assertIn("CRE30XX…", page)
        self.assertIn("旧卡密无法恢复", page)


if __name__ == "__main__":
    unittest.main()
