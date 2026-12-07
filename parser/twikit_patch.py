"""
twikit_patch.py — патч для twikit 2.3.x
Фиксирует:
  1. "Couldn't get KEY_BYTE indices" — фаллбэк
  2. 404 из-за плохого X-Client-Transaction-Id — обходим сломанный ClientTransaction
  3. 404 на SearchTimeline — обновлённый Query ID + актуальные features/variables
"""
import os
import base64
import hashlib
import logging
import math
import random
import time
import bs4

from twikit.x_client_transaction.transaction import ClientTransaction
from twikit.client.gql import Endpoint, GQLClient
import twikit.constants as twikit_constants

log = logging.getLogger(__name__)

# ── Обновлять при 404: Query ID из DevTools → Network → SearchTimeline URL ────
SEARCH_TIMELINE_QUERY_ID = "flaR-PUMshxFWZWPNpq4zA"

# twikit.constants.FEATURES (search_timeline)
ACTUAL_FEATURES = {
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

# ── Sentinel: фиктивный BeautifulSoup чтобы twikit не лез на x.com каждый раз
_DUMMY_SOUP = bs4.BeautifulSoup("<html><body></body></html>", "html.parser")


def _generate_transaction_id(method: str, path: str, **kwargs) -> str:
    """
    Генерирует X-Client-Transaction-Id в правильном формате (70 байт → base64, 94 символа).
    Реальные ID из браузера: 70 байт случайных данных, закодированных в base64 без padding.
    """
    time_now = math.floor((time.time() * 1000 - 1682924400 * 1000) / 1000)
    time_bytes = [(time_now >> (i * 8)) & 0xFF for i in range(4)]
    hash_val = hashlib.sha256(
        f"{method.upper()}!{path}!{time_now}obfiowerehiring".encode()
    ).digest()
    random_num = random.randint(0, 255)
    # 70 байт: 1 random + 16 key_bytes (random) + 4 time + 16 hash + 33 filler
    key_bytes = [random.randint(0, 255) for _ in range(16)]
    filler = [random.randint(0, 255) for _ in range(33)]
    raw = bytes([random_num] + [b ^ random_num for b in (key_bytes + time_bytes + list(hash_val[:16]) + filler)])
    return base64.b64encode(raw).decode().rstrip("=")


async def _patched_init(self, session, headers):
    """
    Заменяет ClientTransaction.init() — не лезет на x.com, просто выставляет sentinel.
    Это предотвращает лишний TCP-запрос на каждый API-вызов.
    """
    self.home_page_response = _DUMMY_SOUP
    self.DEFAULT_ROW_INDEX = 2
    self.DEFAULT_KEY_BYTES_INDICES = [2, 0, 1, 3]
    self.key = None
    self.key_bytes = None
    self.animation_key = None
    log.debug("[tx_patch] ClientTransaction.init() — skipped (using fast path)")


def _patched_generate_transaction_id(self, method: str, path: str, **kwargs) -> str:
    return _generate_transaction_id(method, path)


async def _patched_search_timeline(self, query, product, count, cursor=None):
    """search_timeline с актуальными features и variables."""
    variables = {
        "rawQuery": query,
        "count": count,
        "querySource": "typed_query",
        "product": product,
        "withGrokTranslatedBio": False,
    }
    if cursor is not None:
        variables["cursor"] = cursor
    return await self.gql_get(Endpoint.SEARCH_TIMELINE, variables, ACTUAL_FEATURES)


def apply():
    # 1. Заменяем init — больше не ходим на x.com за каждым запросом
    ClientTransaction.init = _patched_init

    # 2. Заменяем генерацию transaction ID на рабочую реализацию
    ClientTransaction.generate_transaction_id = _patched_generate_transaction_id

    # 3. Обновлённый Query ID
    Endpoint.SEARCH_TIMELINE = Endpoint.url(
        f"{SEARCH_TIMELINE_QUERY_ID}/SearchTimeline"
    )

    # 4. Актуальные features + variables
    GQLClient.search_timeline = _patched_search_timeline

    # 5. Обновляем FEATURES в модуле
    twikit_constants.FEATURES.clear()
    twikit_constants.FEATURES.update(ACTUAL_FEATURES)

    log.info(
        f"[tx_patch] ✅ QueryID={SEARCH_TIMELINE_QUERY_ID[:8]}… | "
        f"init=bypassed | tx_id=synthetic | features={len(ACTUAL_FEATURES)}"
    )
