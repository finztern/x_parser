"""
Запуск (из папки parser/):  python -m unittest discover -s tests -v
Фикстуры — реальные ответы SearchByRawQuery из HAR (07.12.2026).
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import endpoints
import extractors

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


class ExtractorTests(unittest.TestCase):
    def setUp(self):
        extractors._seen_ids.clear()

    def test_latest_all_replies(self):
        tweets, cursor = extractors.extract_search_timeline(load("search_latest.json"))
        self.assertEqual(len(tweets), 20)
        self.assertTrue(cursor)
        t = tweets[0]
        for key in ("content", "author", "username", "created_at", "url",
                    "external_id", "external_parent_id", "metrics"):
            self.assertTrue(t[key] != "" and t[key] is not None, key)
        self.assertTrue(t["created_at"].endswith(".000Z"))
        self.assertTrue(t["url"].startswith("https://x.com/"))
        self.assertNotEqual(t["external_id"], t["external_parent_id"])

    def test_dedup(self):
        data = load("search_latest.json")
        first, _ = extractors.extract_search_timeline(data)
        second, _ = extractors.extract_search_timeline(data)
        self.assertEqual(len(first), 20)
        self.assertEqual(len(second), 0)

    def test_top_modules_only_replies(self):
        tweets, _ = extractors.extract_search_timeline(load("search_top_modules.json"))
        self.assertGreater(len(tweets), 0)
        self.assertTrue(all(t["external_parent_id"] for t in tweets))

    def test_links_from_url_entities(self):
        data = load("search_top_modules.json")
        tweets, _ = extractors.extract_search_timeline(data)
        # хотя бы один твит в фикстуре не должен ломаться на url_entities / media_entities2
        self.assertTrue(all(isinstance(t["content"], str) for t in tweets))


class AuthErrorTests(unittest.TestCase):
    def test_locked_326(self):
        data = {"errors": [{"code": 326, "extensions": {"code": 326, "name": "AuthorizationError"},
                            "message": "this account is temporarily locked"}]}
        self.assertEqual(extractors.auth_error_hint(data), "locked")

    def test_suspended_and_bad_token(self):
        self.assertEqual(extractors.auth_error_hint({"errors": [{"code": 64}]}), "suspended")
        self.assertEqual(extractors.auth_error_hint({"errors": [{"extensions": {"code": 32}}]}), "bad_token")

    def test_suspended_gate_without_code(self):
        data = {"errors": [{"message": "InvalidArgument: ProductDisabled: Closed gate stopped execution of the "
                                       "pipeline (LatestTabSrpDenySuspendedUsers)", "name": "InvalidArgument"}]}
        self.assertEqual(extractors.auth_error_hint(data), "suspended")

    def test_no_auth_error(self):
        self.assertEqual(extractors.auth_error_hint({"errors": [{"code": 88}]}), "")
        self.assertEqual(extractors.auth_error_hint({"data": {}}), "")
        self.assertEqual(extractors.auth_error_hint(None), "")


class EndpointTests(unittest.TestCase):
    def test_url(self):
        self.assertEqual(
            endpoints.url_search(),
            f"https://api.x.com/graphql/{endpoints.QUERY_SEARCH_TIMELINE}/SearchByRawQuery",
        )

    def test_params_only_variables(self):
        p = endpoints.search_timeline_params("filter:replies lang:en", 20, None)
        self.assertEqual(list(p.keys()), ["variables"])
        v = json.loads(p["variables"])
        self.assertEqual(v["rawQuery"], "filter:replies lang:en")
        self.assertEqual(v["product"], "Latest")
        self.assertIsNone(v["cursor"])
        self.assertNotIn(" ", p["variables"].replace("filter:replies lang:en", ""))

    def test_cursor_passed(self):
        v = json.loads(endpoints.search_timeline_params("x", 20, "ABC")["variables"])
        self.assertEqual(v["cursor"], "ABC")


if __name__ == "__main__":
    unittest.main()
