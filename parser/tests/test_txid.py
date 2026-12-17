"""
Проверяет ПОДКЛЮЧЕНИЕ настоящего алгоритма (структура id, подстановка ключа, запасной генератор) на синтетической
странице. Что X примет такой id, тест подтвердить не может — это видно только по живым запросам.
"""
import asyncio
import base64
import hashlib
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import transaction_id as txid

KEY_BYTES = bytes(random.Random(7).randrange(256) for _ in range(48))
KEY_B64 = base64.b64encode(KEY_BYTES).decode()


def home_html() -> str:
    rng = random.Random(3)
    frames = []
    for i in range(4):
        rows = ["C".join(" " + ",".join(str(rng.randrange(256)) for _ in range(11)) + " " for _ in range(16))]
        d = "M 10,30 C" + rows[0]
        frames.append(f'<svg id="loading-x-anim-{i}"><g><path d="M0 0"></path><path d="{d}"></path></g></svg>')
    manifest = ',20:"ondemand.s",21:"other",,20:"0123abcd"'
    return (f'<html><head><meta name="twitter-site-verification" content="{KEY_B64}"/></head>'
            f'<body>{"".join(frames)}<script>{manifest}</script></body></html>')


ONDEMAND_JS = "x=(a[3], 16),(b[7], 16),(c[11], 16),(d[20], 16);"


class FakeResp:
    def __init__(self, text, status=200):
        self.text, self.status_code = text, status


class FakeSession:
    def __init__(self, text=ONDEMAND_JS, status=200):
        self.text, self.status, self.urls = text, status, []

    async def get(self, url, headers=None):
        self.urls.append(url)
        return FakeResp(self.text, self.status)


def reset():
    txid._real = None
    txid._real_at = 0.0
    txid._real_try_at = float("-inf")
    txid._real_logged_fallback = False
    txid._real_fail_n = 0


def decode(tid: str) -> bytes:
    raw = base64.b64decode(tid + "=" * (-len(tid) % 4))
    r = raw[0]
    return bytes(b ^ r for b in raw[1:])


class RealAlgorithmTests(unittest.TestCase):
    def setUp(self):
        reset()

    def test_real_generator_uses_page_key(self):
        sess = FakeSession()
        ok = asyncio.run(txid.init_real(sess, home_html()))
        self.assertTrue(ok)
        self.assertTrue(sess.urls[0].endswith("ondemand.s.0123abcda.js"))
        tid = txid.generate("GET", "/graphql/ABC/SearchByRawQuery")
        payload = decode(tid)
        self.assertEqual(len(payload), 48 + 4 + 16 + 1)            # key + время + хеш + доп. число
        self.assertEqual(payload[:48], KEY_BYTES)                   # настоящий ключ страницы, а не случайный
        self.assertEqual(payload[-1], 3)
        # хеш считается от метода, пути, времени и animation_key
        t = int.from_bytes(payload[48:52], "little")
        ak = txid._real.animation_key
        expect = hashlib.sha256(f"GET!/graphql/ABC/SearchByRawQuery!{t}obfiowerehiring{ak}".encode()).digest()[:16]
        self.assertEqual(payload[52:68], expect)

    def test_page_memory_released(self):
        asyncio.run(txid.init_real(FakeSession(), home_html()))
        self.assertIsNone(txid._real.home_page_response)

    def test_fallback_when_page_broken(self):
        ok = asyncio.run(txid.init_real(FakeSession(), "<html>login wall</html>"))
        self.assertFalse(ok)
        self.assertFalse(txid.real_ready())
        tid = txid.generate("GET", "/graphql/ABC/SearchByRawQuery")      # синтетический запасной, но id выдаётся
        self.assertGreater(len(tid), 60)

    def test_fallback_when_ondemand_http_error(self):
        self.assertFalse(asyncio.run(txid.init_real(FakeSession(status=404), home_html())))

    def test_diagnostics_and_early_retry(self):
        with self.assertLogs(level="WARNING") as cm:
            asyncio.run(txid.init_real(FakeSession(), "<html><title>Что-то пошло не так</title></html>", status=200))
        text = " ".join(cm.output)
        self.assertIn("HTTP 200", text)
        self.assertIn("site-verification=нет", text)
        self.assertFalse(txid.real_is_stale())                       # сразу после неудачи не повторяем
        txid._real_try_at -= 121                                     # первая неудача: повтор через 2 минуты
        self.assertTrue(txid.real_is_stale())
        asyncio.run(txid.init_real(FakeSession(), "<html></html>"))  # вторая неудача: ждём уже 5 минут
        txid._real_try_at -= 121
        self.assertFalse(txid.real_is_stale())
        txid._real_try_at -= 200
        self.assertTrue(txid.real_is_stale())

    def test_staleness_and_retry_window(self):
        self.assertTrue(txid.real_is_stale())                        # ещё не собирали
        asyncio.run(txid.init_real(FakeSession(), "<html></html>"))  # неудача
        self.assertFalse(txid.real_is_stale())                       # рано повторять
        txid._real_try_at -= txid.REAL_RETRY + 1
        self.assertTrue(txid.real_is_stale())
        asyncio.run(txid.init_real(FakeSession(), home_html()))      # успех
        self.assertFalse(txid.real_is_stale())
        txid._real_try_at -= txid.REAL_RETRY + 1
        txid._real_at -= txid.REAL_TTL + 1
        self.assertTrue(txid.real_is_stale())


if __name__ == "__main__":
    unittest.main()
