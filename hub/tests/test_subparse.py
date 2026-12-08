"""Запуск: cd hub && python3 -m unittest discover -s tests -v"""
import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from subparse import decode_subscription, node_key, parse_line, parse_subscription

VLESS_REALITY = "vless://11111111-1111-1111-1111-111111111111@1.2.3.4:443?security=reality&type=tcp&sni=example.com&fp=chrome&pbk=PUBKEY&sid=ab12&flow=xtls-rprx-vision#DE-1"
VLESS_HU      = "vless://22222222-2222-2222-2222-222222222222@host.example:443?security=tls&type=httpupgrade&host=h.example&path=%2Fup&sni=h.example#FR-2"
VLESS_GRPC    = "vless://33333333-3333-3333-3333-333333333333@5.6.7.8:8443?security=tls&type=grpc&serviceName=svc&sni=g.example#NL-3"
HY2           = "hysteria2://pass%3Aword@9.9.9.9:443/?sni=hy.example&insecure=1&obfs=salamander&obfs-password=obfs#US-4"
HY2_MPORT     = "hy2://secret@hy.example:443,20000-30000?sni=hy.example#JP-5"
VMESS         = "vmess://eyJhZGQiOiIxLjEuMS4xIn0="
XHTTP         = "vless://44444444-4444-4444-4444-444444444444@6.6.6.6:443?security=tls&type=xhttp#X"


def sub(*lines):
    return base64.b64encode("\n".join(lines).encode()).decode()


class SubTests(unittest.TestCase):
    def test_decode_base64_and_plain(self):
        self.assertEqual(len(decode_subscription(sub(VLESS_HU, HY2))), 2)
        self.assertEqual(len(decode_subscription("\n".join([VLESS_HU, HY2]))), 2)

    def test_decode_urlsafe_no_padding(self):
        raw = base64.urlsafe_b64encode(("\n".join([VLESS_HU, HY2, VLESS_GRPC])).encode()).decode().rstrip("=")
        self.assertEqual(len(decode_subscription(raw)), 3)

    def test_vless_reality(self):
        p = parse_line(VLESS_REALITY)
        self.assertEqual((p["type"], p["server"], p["port"], p["name"]), ("vless", "1.2.3.4", 443, "DE-1"))
        self.assertEqual(p["reality-opts"], {"public-key": "PUBKEY", "short-id": "ab12"})
        self.assertEqual(p["flow"], "xtls-rprx-vision")

    def test_vless_httpupgrade_and_grpc(self):
        self.assertTrue(parse_line(VLESS_HU)["ws-opts"]["v2ray-http-upgrade"])
        self.assertEqual(parse_line(VLESS_GRPC)["grpc-opts"], {"grpc-service-name": "svc"})

    def test_hysteria2(self):
        p = parse_line(HY2)
        self.assertEqual((p["type"], p["server"], p["port"], p["password"]), ("hysteria2", "9.9.9.9", 443, "pass:word"))
        self.assertTrue(p["skip-cert-verify"])
        self.assertEqual((p["obfs"], p["obfs-password"]), ("salamander", "obfs"))

    def test_hysteria2_port_range(self):
        p = parse_line(HY2_MPORT)
        self.assertEqual((p["port"], p["ports"]), (443, "443,20000-30000"))

    def test_skipped_with_reason(self):
        proxies, skipped = parse_subscription(sub(VLESS_HU, VMESS, XHTTP, HY2))
        self.assertEqual(len(proxies), 2)
        self.assertEqual(len(skipped), 2)

    def test_duplicates_dropped_and_key_ignores_name(self):
        a = VLESS_HU
        b = VLESS_HU.replace("#FR-2", "#renamed")
        proxies, _ = parse_subscription(sub(a, b))
        self.assertEqual(len(proxies), 1)
        self.assertEqual(node_key(parse_line(a)), node_key(parse_line(b)))


class ClashYamlTests(unittest.TestCase):
    def test_clash_yaml_subscription(self):
        yml = """proxies:
  - {name: DE-1, type: vless, server: 1.2.3.4, port: 443, uuid: 11111111-1111-1111-1111-111111111111, tls: true, network: ws}
  - {name: HY-1, type: hysteria2, server: 5.6.7.8, port: 443, password: pw, sni: x.example}
  - {name: SS-1, type: ss, server: 9.9.9.9, port: 8388, cipher: aes-128-gcm, password: p}
"""
        proxies, _ = parse_subscription(yml)
        self.assertEqual(sorted(p["name"] for p in proxies), ["DE-1", "HY-1"])

    def test_garbage_gives_nothing(self):
        self.assertEqual(parse_subscription("<html>Just a moment</html>"), ([], []))


if __name__ == "__main__":
    unittest.main()
