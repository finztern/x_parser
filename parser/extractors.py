"""
extractors.py — парсинг GraphQL ответов Twitter в унифицированные dict.

Поддерживает:
  - SearchTimeline
  - HomeLatestTimeline / HomeTimeline

Возвращает только реплаи (external_parent_id != "").
Дедуплицирует по tweet_id в рамках сессии.
"""
import hashlib
import logging
import os
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger(__name__)

# Ссылки, которых нет в тексте твита (внешние статьи, медиа, превью карточек, цитируемый твит),
# дописываем в конец content в виде « --https://…». Нужны ВСЕ ссылки, даже если текст станет длиннее.
# Выключить: APPEND_LINKS=0
APPEND_LINKS = os.getenv("APPEND_LINKS", "1").lower() not in ("0", "false", "no", "off")
_CARD_IMAGE_KEYS = ("thumbnail_image_original", "thumbnail_image_x_large", "thumbnail_image_large",
                    "summary_photo_image_original", "player_image_original")


def _extra_links(result: dict, legacy: dict, text: str, own_url: str) -> list:
    """Все ссылки твита, которых ещё нет в тексте: t.co и настоящие адреса, медиа, видео, превью, цитата."""
    links = []
    ent = legacy.get("entities") or {}
    for u in ent.get("urls") or []:                                   # ссылки на внешние страницы
        links += [u.get("url"), u.get("expanded_url")]
    media = list(ent.get("media") or []) + list((legacy.get("extended_entities") or {}).get("media") or [])
    for m in media:                                                   # фото / видео / gif
        links += [m.get("url"), m.get("media_url_https")]
        variants = [v for v in ((m.get("video_info") or {}).get("variants") or [])
                    if v.get("content_type") == "video/mp4" and v.get("url")]
        if variants:
            links.append(max(variants, key=lambda v: v.get("bitrate") or 0)["url"])
    for bv in ((result.get("card") or {}).get("legacy") or {}).get("binding_values") or []:   # превью ссылки
        key, val = bv.get("key"), bv.get("value") or {}
        if key == "card_url":
            links.append(val.get("string_value"))
        elif key in _CARD_IMAGE_KEYS:
            links.append((val.get("image_value") or {}).get("url"))
    q = legacy.get("quoted_status_permalink") or {}                   # цитируемый твит
    links += [q.get("url"), q.get("expanded")]

    out, seen = [], set()
    for link in links:
        if not isinstance(link, str):
            continue
        link = link.strip()
        if not link.startswith(("http://", "https://")) or link in seen or link in text or link == own_url:
            continue
        seen.add(link)
        out.append(link)
    return out


# Глобальный кэш виденных ID (сбрасывается только при рестарте контейнера)
_seen_ids: set = set()
_SEEN_MAX = 500_000


def _dedup(tweet_id: str) -> bool:
    """True если ID уже видели (дубликат)."""
    if tweet_id in _seen_ids:
        return True
    _seen_ids.add(tweet_id)
    if len(_seen_ids) > _SEEN_MAX:
        # Удаляем старую половину (простой LRU)
        to_remove = list(_seen_ids)[: _SEEN_MAX // 2]
        for i in to_remove:
            _seen_ids.discard(i)
    return False


def _fmt_date(raw: str) -> str:
    """Конвертирует "Mon Jan 15 12:00:00 +0000 2024" → ISO8601."""
    if not raw:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        return datetime.strptime(raw, "%a %b %d %H:%M:%S +0000 %Y").strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse_tweet(ic: dict) -> Optional[dict]:
    """Парсит itemContent в унифицированный tweet dict. None если не подходит."""
    if ic.get("itemType") != "TimelineTweet":
        return None
    if ic.get("promotedMetadata"):
        return None  # Реклама

    result = ic.get("tweet_results", {}).get("result", {})
    if not result:
        return None

    # TweetWithVisibilityResults — разворачиваем
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet", {})

    typename = result.get("__typename", "")
    if typename in ("TweetTombstone", "") or not typename:
        return None

    legacy = result.get("legacy", {})
    if not legacy:
        return None

    # Только реплаи
    parent_id = legacy.get("in_reply_to_status_id_str", "")
    if not parent_id:
        return None

    # Не берём ретвиты
    text = legacy.get("full_text", "").strip()
    if not text or text.startswith("RT @"):
        return None

    tweet_id = legacy.get("id_str") or result.get("rest_id", "")
    if not tweet_id:
        return None

    if _dedup(tweet_id):
        return None  # Дубликат

    # Автор
    ur        = result.get("core", {}).get("user_results", {}).get("result", {})
    if ur.get("__typename") == "UserUnavailable":
        return None

    uid       = ur.get("rest_id", "")
    ur_core   = ur.get("core", {})
    ur_legacy = ur.get("legacy", {})
    screen_name = (
        ur_core.get("screen_name", "")
        or ur_legacy.get("screen_name", "")
        or ""
    ).strip()

    if not screen_name or screen_name.isdigit() or screen_name.lower() == "unknown":
        return None

    author_hash = hashlib.sha1((uid or screen_name).encode()).hexdigest()

    own_url = f"https://x.com/{screen_name}/status/{tweet_id}"
    content = text
    if APPEND_LINKS:
        extra = _extra_links(result, legacy, text, own_url)
        if extra:
            content = text + "".join(f" --{link}" for link in extra)

    # Метрики
    likes    = legacy.get("favorite_count", 0)
    retweets = legacy.get("retweet_count", 0)
    replies  = legacy.get("reply_count", 0)

    return {
        "content":            content,
        "_plain":             text,     # служебное (в коллектор не уходит): текст без дописанных ссылок
        "author":             author_hash,
        "username":           screen_name,
        "created_at":         _fmt_date(legacy.get("created_at", "")),
        "url":                own_url,
        "external_id":        tweet_id,
        "external_parent_id": parent_id,
        "title":              text[:50],
        "domain":             "x.com",
        "metrics": {
            "likes":    likes,
            "retweets": retweets,
            "replies":  replies,
        },
    }


def _walk_instructions(instructions: list) -> tuple[list, Optional[str]]:
    """
    Обходит instructions GraphQL ответа.
    Возвращает (tweets, next_cursor).
    """
    tweets      = []
    next_cursor = None

    for instr in instructions:
        itype = instr.get("type", "")

        if itype == "TimelineAddEntries":
            for entry in instr.get("entries", []):
                entry_id = entry.get("entryId", "")
                content  = entry.get("content", {})
                etype    = content.get("entryType", "")

                # Курсор для пагинации
                if etype == "TimelineTimelineCursor":
                    if content.get("cursorType") == "Bottom":
                        next_cursor = content.get("value")
                    continue

                if etype == "TimelineTimelineItem":
                    t = _parse_tweet(content.get("itemContent", {}))
                    if t:
                        tweets.append(t)

                elif etype == "TimelineTimelineModule":
                    for iw in content.get("items", []):
                        t = _parse_tweet(iw.get("item", {}).get("itemContent", {}))
                        if t:
                            tweets.append(t)

        elif itype == "TimelineReplaceEntry":
            # Обновлённый курсор
            entry   = instr.get("entry", {})
            content = entry.get("content", {})
            if content.get("entryType") == "TimelineTimelineCursor":
                if content.get("cursorType") == "Bottom":
                    next_cursor = content.get("value")

    return tweets, next_cursor


def extract_search_timeline(data: dict) -> tuple[list, Optional[str]]:
    instructions = (
        data.get("data", {})
            .get("search_by_raw_query", {})
            .get("search_timeline", {})
            .get("timeline", {})
            .get("instructions", [])
    )
    return _walk_instructions(instructions)


def extract_home_timeline(data: dict) -> tuple[list, Optional[str]]:
    instructions = (
        data.get("data", {})
            .get("home", {})
            .get("home_timeline_urt", {})
            .get("instructions", [])
    )
    return _walk_instructions(instructions)
