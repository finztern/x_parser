"""
endpoints.py — САМЫЙ АКТУАЛЬНЫЙ Query ID (24.03.2026 18:53+)
"""

import json
import os

BASE_URL = "https://x.com/i/api/graphql"

# ── САМЫЙ СВЕЖИЙ Query ID ───────────────────────────────────────────────────
# SearchTimeline / Home* — держим в синхроне с twikit main (twikit/client/gql.py)
QUERY_SEARCH_TIMELINE      = os.getenv("QUERY_SEARCH_TIMELINE",      "flaR-PUMshxFWZWPNpq4zA")
QUERY_HOME_LATEST_TIMELINE = os.getenv("QUERY_HOME_LATEST_TIMELINE", "U0cdisy7QFIoTfu3-Okw0A")
QUERY_HOME_TIMELINE        = os.getenv("QUERY_HOME_TIMELINE",        "-X_hcgQzmHGl29-UXxz4sw")

# twikit.constants.FEATURES — то же, что передаёт GQLClient.search_timeline()
FEATURES_SEARCH_TIMELINE_DICT = {
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "tweetypie_unmention_optimization_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "rweb_video_timestamps_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "responsive_web_media_download_video_enabled": False,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}
FEATURES_TIMELINE = json.dumps(FEATURES_SEARCH_TIMELINE_DICT)


def search_timeline_variables(query: str, count: int = 20, cursor: str = None) -> dict:
    variables = {
        "rawQuery": query,
        "count": count,
        "querySource": "typed_query",
        "product": "Latest",
    }
    if cursor:
        variables["cursor"] = cursor
    return variables


def search_timeline_params(query: str, count: int = 20, cursor: str = None) -> dict:
    # json.dumps без separators — как twikit.utils.flatten_params (пробелы после : и ,)
    variables = search_timeline_variables(query, count, cursor)
    return {
        "variables": json.dumps(variables),
        "features": FEATURES_TIMELINE,
    }


def search_timeline_post_body(query: str, count: int = 20, cursor: str = None) -> dict:
    """Тело POST как twikit GQLClient.gql_post (dict, не строки)."""
    return {
        "variables": search_timeline_variables(query, count, cursor),
        "features": FEATURES_SEARCH_TIMELINE_DICT,
        "queryId": QUERY_SEARCH_TIMELINE,
    }


def home_latest_timeline_params(count: int = 40, cursor: str = None) -> dict:
    variables = {
        "count": count,
        "includePromotedContent": True,
        "latestControlAvailable": True,
        "requestContext": "launch",
        "withCommunity": True,
    }
    if cursor:
        variables["cursor"] = cursor
    else:
        variables["seenTweetIds"] = []
    return {
        "variables": json.dumps(variables),
        "features": FEATURES_TIMELINE,
    }


def url_search() -> str:
    return f"{BASE_URL}/{QUERY_SEARCH_TIMELINE}/SearchTimeline"

def url_home_latest() -> str:
    return f"{BASE_URL}/{QUERY_HOME_LATEST_TIMELINE}/HomeLatestTimeline"

def url_home() -> str:
    return f"{BASE_URL}/{QUERY_HOME_TIMELINE}/HomeTimeline"


MAIN_QUERY = os.getenv("MAIN_QUERY", "filter:replies min_faves:0 lang:en")

ROTATION_QUERIES = [
    "crypto filter:replies lang:en min_faves:1",
    "AI filter:replies lang:en min_faves:1",
    "bitcoin filter:replies lang:en min_faves:1",
    "news filter:replies lang:en min_faves:1",
    "politics filter:replies lang:en min_faves:1",
    "tech filter:replies lang:en min_faves:1",
    "sports filter:replies lang:en min_faves:1",
]
