import json
import tempfile
import unittest
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch
from urllib.parse import parse_qs

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from payment_gateway import (
    create_payment,
    calculate_payment_total,
    load_settings,
    PaymentGatewayRejected,
    PaymentRequestTimedOut,
    save_settings,
    sign_content,
    sign_v1,
    sign_v2,
    validate_settings,
    verify_v1,
    verify_v2,
    qr_svg_data,
)


class PaymentGatewayTests(unittest.TestCase):
    def test_percentage_and_fixed_fee_are_added_with_cent_rounding(self):
        fee, total = calculate_payment_total("45.00", "2", "0.30")

        self.assertEqual(fee, Decimal("1.20"))
        self.assertEqual(total, Decimal("46.20"))

    def test_v1_signature_ignores_signature_fields_and_verifies_callback(self):
        callback = {
            "pid": "merchant-7",
            "out_trade_no": "a" * 32,
            "trade_no": "gateway-123",
            "money": "45.00",
            "trade_status": "TRADE_SUCCESS",
            "sign_type": "MD5",
        }
        callback["sign"] = sign_v1(callback, "merchant-key")

        self.assertEqual(
            sign_content({"b": "2", "a": "1", "sign": "ignore", "empty": ""}),
            "a=1&b=2",
        )
        self.assertTrue(verify_v1(callback, "merchant-key"))
        callback["money"] = "44.99"
        self.assertFalse(verify_v1(callback, "merchant-key"))

    def test_v2_rsa_signature_verifies_only_unchanged_parameters(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        public_pem = private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        values = {"pid": "merchant-7", "out_trade_no": "a" * 32, "money": "45.00"}
        values["sign"] = sign_v2(values, private_pem)
        values["sign_type"] = "RSA"

        self.assertTrue(verify_v2(values, public_pem))
        values["money"] = "46.00"
        self.assertFalse(verify_v2(values, public_pem))

    def test_settings_persist_and_keep_secrets_out_of_public_settings(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "payment-settings.json"
            settings = {
                "enabled": True,
                "gateway_url": "https://pay.example.test",
                "merchant_id": "merchant-7",
                "epay_version": "v1",
                "merchant_key": "secret-value",
                "activation_price": "45.00",
                "renewal_price": "45.00",
            }
            save_settings(path, settings)
            loaded = validate_settings(load_settings(path))

        self.assertEqual(loaded["merchant_key"], "secret-value")
        self.assertEqual(loaded["activation_price"], "45.00")

    @patch("payment_gateway.urlopen")
    def test_v1_checkout_posts_signed_order_and_returns_gateway_url(self, mocked_urlopen):
        mocked_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            "code": 1,
            "payurl": "https://checkout.example.test/order/abc",
            "trade_no": "trade-abc",
        }).encode()
        settings = validate_settings({
            "enabled": True,
            "gateway_url": "https://pay.example.test",
            "merchant_id": "merchant-7",
            "epay_version": "v1",
            "merchant_key": "secret-value",
            "activation_price": "45.00",
            "renewal_price": "45.00",
        })

        payment = create_payment(
            settings,
            {"order_no": "a" * 32, "kind_label": "开通卡密", "kind": "activation", "days": 30, "amount": 45},
            "alipay",
            "198.51.100.1",
            "https://panel.example.test/payments/epay/notify",
            "https://panel.example.test/payments/return",
        )

        self.assertEqual(payment["payment_url"], "https://checkout.example.test/order/abc")
        self.assertEqual(payment["trade_no"], "trade-abc")
        self.assertEqual(payment["qr_payload"], "")
        request = mocked_urlopen.call_args.args[0]
        fields = parse_qs(request.data.decode())
        self.assertEqual(fields["pid"], ["merchant-7"])
        self.assertEqual(fields["out_trade_no"], ["a" * 32])
        self.assertEqual(fields["money"], ["45.00"])
        self.assertEqual(fields["sign_type"], ["MD5"])
        self.assertEqual(fields["sign"], [sign_v1({key: values[0] for key, values in fields.items()}, "secret-value")])

    @patch("payment_gateway.urlopen")
    def test_qr_only_response_is_returned_for_local_qr_rendering(self, mocked_urlopen):
        mocked_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            "code": 1,
            "qrcode": "weixin://wxpay/bizpayurl?pr=example",
        }).encode()
        settings = {
            "enabled": True,
            "gateway_url": "https://pay.example.test",
            "merchant_id": "merchant-7",
            "epay_version": "v1",
            "merchant_key": "secret-value",
        }

        payment = create_payment(
            settings,
            {"order_no": "b" * 32, "kind_label": "续费卡密", "kind": "renewal", "days": 30, "amount": 45},
            "wxpay",
            "198.51.100.1",
            "https://panel.example.test/payments/epay/notify",
            "https://panel.example.test/payments/return",
        )

        self.assertEqual(payment["payment_url"], "")
        self.assertEqual(payment["qr_payload"], "weixin://wxpay/bizpayurl?pr=example")
        self.assertTrue(qr_svg_data(payment["qr_payload"]).startswith("PD94bWwg"))

    @patch("payment_gateway.urlopen")
    def test_gateway_rejection_includes_provider_message_without_exposing_request_secret(self, mocked_urlopen):
        mocked_urlopen.side_effect = HTTPError(
            "https://pay.example.test/mapi.php",
            403,
            "Forbidden",
            {},
            BytesIO(b'{"msg":"wxpay is not enabled for this merchant"}'),
        )
        settings = {
            "enabled": True,
            "gateway_url": "https://pay.example.test",
            "merchant_id": "merchant-7",
            "epay_version": "v1",
            "merchant_key": "private-merchant-secret",
        }

        with self.assertRaisesRegex(PaymentGatewayRejected, "wxpay is not enabled") as rejected:
            create_payment(
                settings,
                {"order_no": "c" * 32, "kind_label": "开通卡密", "kind": "activation", "days": 30, "amount": 45},
                "wxpay",
                "198.51.100.1",
                "https://panel.example.test/payments/epay/notify",
                "https://panel.example.test/payments/return",
            )

        self.assertNotIn("private-merchant-secret", str(rejected.exception))

    @patch("payment_gateway.urlopen", side_effect=TimeoutError("The read operation timed out"))
    def test_gateway_timeout_is_distinguished_from_a_definitive_decline(self, _mocked_urlopen):
        settings = {
            "enabled": True,
            "gateway_url": "https://pay.example.test",
            "merchant_id": "merchant-7",
            "epay_version": "v1",
            "merchant_key": "secret-value",
        }

        with self.assertRaisesRegex(PaymentRequestTimedOut, "订单状态待确认"):
            create_payment(
                settings,
                {"order_no": "d" * 32, "kind_label": "开通卡密", "kind": "activation", "days": 30, "amount": 45},
                "wxpay",
                "198.51.100.1",
                "https://panel.example.test/payments/epay/notify",
                "https://panel.example.test/payments/return",
            )


if __name__ == "__main__":
    unittest.main()
