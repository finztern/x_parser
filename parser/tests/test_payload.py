"""Проверка формата item для коллектора (см. спецификацию: content/summary/title/external_parent_id...)."""
import copy
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import extractors

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
ALLOWED = {"content", "external_id", "external_parent_id", "created_at", "url", "title", "author", "username",
           "domain", "summary", "_plain", "collected_at"}


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


def first_item(data):
    ents = data["data"]["search_by_raw_query"]["search_timeline"]["timeline"]["instructions"][0]["entries"]
    for e in ents:
        if e["content"]["__typename"] == "TimelineTimelineItem":
            return e["content"]["content"]
    raise AssertionError("нет твитов")


class PayloadTests(unittest.TestCase):
    def setUp(self):
        extractors._seen_ids.clear()
        extractors.ALLOW_POSTS = False

    def test_fields_match_spec(self):
        tweets, _ = extractors.extract_search_timeline(load("search_latest.json"))
        t = tweets[0]
        self.assertTrue(set(t) <= ALLOWED, set(t) - ALLOWED)          # ничего лишнего (metrics и т.п.)
        for k in ("content", "external_id", "external_parent_id", "created_at", "url", "domain", "title"):
            self.assertIn(k, t)
        self.assertEqual(t["title"], "")
        self.assertEqual(t["domain"], "x.com")
        self.assertRegex(t["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertRegex(t["author"], r"^[0-9a-f]{40}$")
        self.assertEqual(t["url"], f"https://x.com/{t['username']}/status/{t['external_id']}")

    def test_summary_is_json_string_with_known_keys(self):
        tweets, _ = extractors.extract_search_timeline(load("search_latest.json"))
        known = {"user_followers_count", "user_following_count", "user_created_at", "profile_image_url",
                 "user_description", "user_verified", "user_blue_verified"}
        for t in tweets:
            self.assertIsInstance(t["summary"], str)                  # строка, а не объект
            d = json.loads(t["summary"])
            self.assertTrue(set(d) <= known)
            self.assertIsInstance(d["user_followers_count"], int)
            self.assertIsInstance(d["user_following_count"], int)
            self.assertIsInstance(d["user_blue_verified"], bool)
            self.assertTrue(d["profile_image_url"].startswith("https://pbs.twimg.com/"))

    def test_missing_values_not_invented(self):
        # в ответе поиска нет даты регистрации и «старой» галочки → ключей нет, значения не выдуманы
        tweets, _ = extractors.extract_search_timeline(load("search_latest.json"))
        for t in tweets:
            d = json.loads(t["summary"])
            self.assertNotIn("user_created_at", d)
            self.assertNotIn("user_verified", d)

    def test_user_summary_variants(self):
        ur = {"relationship_counts": {"followers": 0, "following": 5}, "avatar": {"image_url": "https://pbs.twimg.com/a.jpg"},
              "profile_bio": {"description": ""}, "verification": {"is_blue_verified": False, "verified": False},
              "core": {"created_at": "Wed Oct 10 20:19:24 +0000 2018"}}
        d = json.loads(extractors.user_summary(ur))
        self.assertEqual(d["user_followers_count"], 0)                # ноль — это значение
        self.assertIs(d["user_verified"], False)
        self.assertEqual(d["user_created_at"], "2018-10-10T20:19:24Z")
        self.assertNotIn("user_description", d)                       # пустое описание — «нет значения»
        self.assertIsNone(extractors.user_summary({}))
        old = {"legacy": {"followers_count": 7, "friends_count": 2, "verified": True,
                          "created_at": "Wed Oct 10 20:19:24 +0000 2018", "description": "bio"}}
        d2 = json.loads(extractors.user_summary(old))
        self.assertEqual((d2["user_followers_count"], d2["user_verified"], d2["user_description"]), (7, True, "bio"))

    def test_content_links_format(self):
        item = copy.deepcopy(first_item(load("search_latest.json")))
        r = item["tweet_results"]["result"]
        r["url_entities"] = [{"url": "https://t.co/abc", "expanded_url": "https://example.com/page"}]
        tweets = extractors._parse_tweet(item)
        text = tweets["_plain"]
        self.assertEqual(tweets["content"], f"{text} -- https://t.co/abc https://example.com/page")

    def test_post_selfref_only_when_allowed(self):
        item = copy.deepcopy(first_item(load("search_latest.json")))
        r = item["tweet_results"]["result"]
        r.pop("reply_to_results", None)
        r["legacy"].pop("in_reply_to_status_id_str", None)
        self.assertIsNone(extractors._parse_tweet(copy.deepcopy(item)))     # по умолчанию посты не берём
        extractors._seen_ids.clear()
        extractors.ALLOW_POSTS = True
        t = extractors._parse_tweet(copy.deepcopy(item))
        self.assertEqual(t["external_parent_id"], t["external_id"])


if __name__ == "__main__":
    unittest.main()
