import re
import subprocess
import sys
import unittest
from pathlib import Path


CLUSTER_DIR = Path(__file__).resolve().parents[1]
INSTALLER = CLUSTER_DIR / "install-node.sh"


def parse_node_api_url(api_url):
    script = INSTALLER.read_text(encoding="utf-8")
    match = re.search(
        r'node_api_info="\$\(python3 - "\$NODE_API_URL" <<\'PY\'\n(.*?)\nPY\n',
        script,
        re.DOTALL,
    )
    if not match:
        raise AssertionError("node API URL parser block not found in installer")
    return subprocess.run(
        [sys.executable, "-c", match.group(1), api_url],
        capture_output=True,
        text=True,
        check=False,
    )


class InstallNodeConfigTests(unittest.TestCase):
    def test_default_https_port_uses_standard_caddy_challenges(self):
        result = parse_node_api_url("https://zj2-api.example.test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "zj2-api.example.test|443|standard")

    def test_custom_https_port_uses_aliyun_dns_challenge(self):
        for url, expected in (
            ("https://zj2-api.example.test:8443", "zj2-api.example.test|8443|dns01"),
            ("https://zj2-api.example.test:10443", "zj2-api.example.test|10443|dns01"),
        ):
            with self.subTest(url=url):
                result = parse_node_api_url(url)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_private_http_does_not_enable_public_caddy_challenges(self):
        result = parse_node_api_url("http://10.8.0.2:8081")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "||private")


if __name__ == "__main__":
    unittest.main()
