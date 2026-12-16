"""Запуск (из parser/): python -m unittest discover -s tests -v"""
import asyncio
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(HERE, "..", "..", "hub"))

import runner


class HelperTests(unittest.TestCase):
    def test_numbers(self):
        self.assertEqual(runner.parse_numbers("1-3,7, 9-10"), [1, 2, 3, 7, 9, 10])
        with self.assertRaises(ValueError):
            runner.parse_numbers("a")

    def test_query_ranges(self):
        r = runner.parse_query_ranges("1-14=filter:replies lang:en;15-28=filter:replies lang:en -filter:links")
        self.assertEqual(runner.query_for(3, r, "d"), "filter:replies lang:en")
        self.assertEqual(runner.query_for(15, r, "d"), "filter:replies lang:en -filter:links")
        self.assertEqual(runner.query_for(40, r, "d"), "d")

    def test_discover_auto(self):
        with tempfile.TemporaryDirectory() as d:
            for n in (3, 1, 12):
                open(os.path.join(d, f"cookies_{n}.json"), "w").close()
            open(os.path.join(d, "meta_1.json"), "w").close()
            self.assertEqual(runner.discover_accounts("auto", d), [1, 3, 12])

    def test_read_kv_and_selector(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "b.conf")
            open(p, "w").write("# c\n1 = ip:1.2.3.4\naccount_2 = vless://u@h:443#t\nмусор\n")
            kv = runner.read_kv(p)
            self.assertEqual(kv, {1: "ip:1.2.3.4", 2: "vless://u@h:443#t"})
            open(p, "a").write("3 = key:4cf52a31cc18  # 🇳🇱 LTE Авто (46.243.142.12:443, порт 20001)\n4 = #12\n")
            kv = runner.read_kv(p)
            self.assertEqual((kv[3], kv[4]), ("key:4cf52a31cc18", "#12"))
            self.assertEqual(runner.selector_for(1, kv, {})[0], "ip:1.2.3.4")
            sel, src = runner.selector_for(2, {}, {2: "vless://u@h:443#t"})
            self.assertTrue(sel.startswith("key:") and src == "vless.conf")
            self.assertEqual(runner.selector_for(9, {}, {}), (None, ""))
            sel, _ = runner.selector_for(5, {5: "vless://u@h:443#t"}, {})      # ссылка прямо в bindings.conf
            self.assertEqual(sel, runner.selector_for(2, {}, {2: "vless://u@h:443#t"})[0])

    def test_vless_key_matches_hub(self):
        from subparse import parse_line
        for url in ("vless://11111111-1111-1111-1111-111111111111@Host.Example:8443?security=tls&type=ws#A",
                    "vless://AbCdEf-uuid@1.2.3.4?security=tls&type=grpc&serviceName=s#B"):
            self.assertEqual(runner.vless_key(url), parse_line(url)["_key"])


class SupervisorTests(unittest.TestCase):
    def test_spawn_prefix_and_restart(self):
        stub = textwrap.dedent("""
            import os, sys
            print("hello", os.environ["PARSER_INDEX"], os.environ["NODE"], os.environ["MAIN_QUERY"])
            sys.exit(3)
        """)
        with tempfile.TemporaryDirectory() as d:
            for n in (1, 2):
                open(os.path.join(d, f"cookies_{n}.json"), "w").write("[]")
            stub_path = os.path.join(d, "stub.py")
            open(stub_path, "w").write(stub)
            open(os.path.join(d, "b.conf"), "w").write("1 = #5\n2 = ip:9.9.9.9\n")
            env = dict(os.environ, COOKIES_DIR=d, BINDINGS_FILE=os.path.join(d, "b.conf"), VLESS_FILE="/nonexistent",
                       RUNNER_CMD=f"{sys.executable} {stub_path}", RESTART_BASE_SEC="1", START_SPREAD_SEC="0",
                       VPN_HUB_API="http://x", QUERY_RANGES="1-1=qa;2-2=qb", ACCOUNTS="auto")
            p = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "runner.py")], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                import time
                time.sleep(3.5)
            finally:
                p.terminate()
            out = p.communicate(timeout=15)[0]
        self.assertIn("[p1] hello 1 #5 qa", out)
        self.assertIn("[p2] hello 2 ip:9.9.9.9 qb", out)
        self.assertGreaterEqual(out.count("[p1] hello"), 2)      # перезапустился после падения
        self.assertIn("перезапуск через", out)


class RestartCommandTests(unittest.TestCase):
    def test_restart_file_restarts_child(self):
        import time
        stub = "import os,time\nprint('up', os.environ['PARSER_INDEX'], flush=True)\ntime.sleep(60)\n"
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "status", "runner_cmd"))
            open(os.path.join(d, "cookies_1.json"), "w").write("[]")
            stub_path = os.path.join(d, "stub.py")
            open(stub_path, "w").write(stub)
            env = dict(os.environ, COOKIES_DIR=d, STATUS_DIR=os.path.join(d, "status"), BINDINGS_FILE="/nonexistent",
                       VLESS_FILE="/nonexistent", RUNNER_CMD=f"{sys.executable} {stub_path}", START_SPREAD_SEC="0",
                       RUNNER_POLL_SEC="0.5", ACCOUNTS="auto", NODE_1="#1", VPN_HUB_API="http://x")
            p = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "runner.py")], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                time.sleep(1.5)
                open(os.path.join(d, "status", "runner_cmd", "restart_1"), "w").close()
                time.sleep(2.5)
            finally:
                p.terminate()
            out = p.communicate(timeout=15)[0]
        self.assertEqual(out.count("[p1] up 1"), 2, out)
        self.assertIn("перезапуск по команде", out)


if __name__ == "__main__":
    unittest.main()
