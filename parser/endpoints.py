"""
endpoints.py — GraphQL-эндпоинты X.

Поиск (с 12.2026): операция SearchByRawQuery на api.x.com (раньше SearchTimeline на x.com/i/api).
  GET https://api.x.com/graphql/{queryId}/SearchByRawQuery?variables={...}
  Параметра `features` больше нет — только `variables` (компактный JSON, как у веб-клиента).
Обновлять queryId: DevTools → Network → фильтр «SearchByRawQuery» → ID из URL (см. README).
"""

import json
import os

BASE_URL        = os.getenv("GQL_BASE_URL",      "https://api.x.com/graphql")
# Для Home* остаётся старый хост — эти эндпоинты в этой правке не трогали
BASE_URL_LEGACY = "https://x.com/i/api/graphql"

# ── Query ID ────────────────────────────────────────────────────────────────
# Имя переменной окружения оставлено прежним (QUERY_SEARCH_TIMELINE), чтобы не ломать .env / compose.
QUERY_SEARCH_TIMELINE      = os.getenv("QUERY_SEARCH_TIMELINE",      "QpEaoQd4jrW8rPdMhYNQgA")
QUERY_HOME_LATEST_TIMELINE = os.getenv("QUERY_HOME_LATEST_TIMELINE", "U0cdisy7QFIoTfu3-Okw0A")
QUERY_HOME_TIMELINE        = os.getenv("QUERY_HOME_TIMELINE",        "-X_hcgQzmHGl29-UXxz4sw")
SEARCH_OPERATION           = "SearchByRawQuery"

# Home* — старые features (поиск их больше не использует)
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

# Relay-флаги из реального запроса веб-клиента (HAR от 07.12.2026).
# Если X начнёт отвечать 400 — сверь этот список с DevTools.
SEARCH_RELAY_FLAGS = {
    "withMediaGridTweet": False,
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider": True,
    "__relay_internal__pv__replydownvoteenabledrelayprovider": False,
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider": True,
    "__relay_internal__pv__liveeventpostcontextenabledrelayprovider": True,
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider": True,
    "__relay_internal__pv__timelineuserbioautotranslationrelayprovider": True,
}


def _dumps(obj) -> str:
    """Компактный JSON — как JSON.stringify в браузере."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def search_timeline_variables(query: str, count: int = 20, cursor: str = None,
                              product: str = "Latest") -> dict:
    variables = {
        "rawQuery": query,
        "product": product,
        "querySource": "typed_query",
        "count": count,
        "cursor": cursor,          # null на первой странице — так шлёт веб-клиент
    }
    variables.update(SEARCH_RELAY_FLAGS)
    return variables


def search_timeline_params(query: str, count: int = 20, cursor: str = None) -> dict:
    # Только variables: параметра features в SearchByRawQuery нет
    return {"variables": _dumps(search_timeline_variables(query, count, cursor))}


def search_timeline_post_body(query: str, count: int = 20, cursor: str = None) -> dict:
    """Тело POST (запасной путь при пустом/404 ответе на GET)."""
    return {
        "variables": search_timeline_variables(query, count, cursor),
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
    return f"{BASE_URL}/{QUERY_SEARCH_TIMELINE}/{SEARCH_OPERATION}"

def url_home_latest() -> str:
    return f"{BASE_URL_LEGACY}/{QUERY_HOME_LATEST_TIMELINE}/HomeLatestTimeline"

def url_home() -> str:
    return f"{BASE_URL_LEGACY}/{QUERY_HOME_TIMELINE}/HomeTimeline"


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
