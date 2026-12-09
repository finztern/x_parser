"""Сверка отпечатка: профиль TLS, UA, sec-ch-ua. Эталон — заголовки реального Chrome 156 (Linux) из HAR."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fpmeta

REAL_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
REAL_SEC = '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"'


def make_fp(major_ua=156, imp_env="1"):
    with tempfile.TemporaryDirectory() as d:
        cookies = os.path.join(d, "cookies_1.json")
        meta = {"user_agent": REAL_UA.replace("156", str(major_ua)), "sec_ch_ua": fpmeta.chrome_sec_ch_ua(major_ua),
                "sec_ch_ua_platform": '"Linux"', "sec_ch_ua_mobile": "?0", "languages": ["ru-RU", "ru", "en-US", "en"]}
        json.dump(meta, open(os.path.join(d, "meta_1.json"), "w"))
        old = os.environ.get("FP_ALIGN")
        os.environ["FP_ALIGN"] = imp_env
        try:
            return fpmeta.load_fingerprint(cookies, {})
        finally:
            if old is None:
                os.environ.pop("FP_ALIGN", None)
            else:
                os.environ["FP_ALIGN"] = old


class FingerprintTests(unittest.TestCase):
    def test_sec_ch_ua_generator_matches_real_chrome_156(self):
        self.assertEqual(fpmeta.chrome_sec_ch_ua(156), REAL_SEC)

    def test_headers_aligned_to_tls_profile(self):
        fp = make_fp(156)                                   # самый свежий профиль curl_cffi может быть старше 156
        imp_major = int(fp["impersonate"][6:])
        self.assertEqual(fp["major"], imp_major)
        self.assertIn(f"Chrome/{imp_major}.", fp["user_agent"])
        self.assertIn(f'"Google Chrome";v="{imp_major}"', fp["sec_ch_ua"])
        self.assertEqual(fpmeta.consistency_problems(fp), [])

    def test_align_can_be_disabled(self):
        fp = make_fp(156, imp_env="0")
        if int(fp["impersonate"][6:]) != 156:                # профиля 156 в установленном curl_cffi нет
            self.assertIn("Chrome/156", fp["user_agent"])
            self.assertTrue(any("TLS/HTTP2" in p for p in fpmeta.consistency_problems(fp)))

    def test_detects_mismatches(self):
        fp = {"user_agent": REAL_UA, "sec_ch_ua": fpmeta.chrome_sec_ch_ua(150), "impersonate": "chrome150",
              "sec_ch_ua_platform": '"Windows"', "sec_ch_ua_mobile": "?0"}
        text = " | ".join(fpmeta.consistency_problems(fp))
        self.assertIn("sec-ch-ua", text)                       # 156 в UA против 150 в sec-ch-ua
        self.assertIn("ОС в UA", text)                         # Linux в UA, Windows в platform
        fp2 = dict(fp, sec_ch_ua=REAL_SEC, sec_ch_ua_platform='"Linux"', sec_ch_ua_mobile="?1")
        self.assertTrue(any("mobile" in p for p in fpmeta.consistency_problems(fp2)))

    def test_consistent_real_headers_pass(self):
        fp = {"user_agent": REAL_UA, "sec_ch_ua": REAL_SEC, "impersonate": "chrome156",
              "sec_ch_ua_platform": '"Linux"', "sec_ch_ua_mobile": "?0"}
        self.assertEqual(fpmeta.consistency_problems(fp), [])


if __name__ == "__main__":
    unittest.main()
