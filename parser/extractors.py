"""
extractors.py — парсинг GraphQL ответов Twitter в унифицированные dict.

Поддерживает:
  - SearchByRawQuery (новая схема, snake_case) и старый SearchTimeline
  - HomeLatestTimeline / HomeTimeline

Возвращает только реплаи (external_parent_id != "").
Дедуплицирует по tweet_id в рамках сессии.
"""
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional

log = logging.getLogger(__name__)

# Ссылки, которых нет в тексте твита (внешние статьи, медиа, превью карточек, цитируемый твит),
# дописываем в конец content в виде « --https://…». Нужны ВСЕ ссылки, даже если текст станет длиннее.
# Выключить: APPEND_LINKS=0
APPEND_LINKS = os.getenv("APPEND_LINKS", "1").lower() not in ("0", "false", "no", "off")
# Не-реплаи (посты). По умолчанию парсер берёт только реплаи. ALLOW_POSTS=1 — брать и посты:
# для них external_parent_id = external_id (self-reference, требование коллектора для X).
ALLOW_POSTS = os.getenv("ALLOW_POSTS", "0").lower() in ("1", "true", "yes", "on")
_CARD_IMAGE_KEYS = ("thumbnail_image_original", "thumbnail_image_x_large", "thumbnail_image_large",
                    "summary_photo_image_original", "player_image_original")


def _extra_links(result: dict, legacy: dict, text: str, own_url: str) -> list:
    """Все ссылки твита, которых ещё нет в тексте: t.co и настоящие адреса, медиа, видео, превью, цитата.

    Понимает обе схемы: старую (legacy.entities / extended_entities) и новую
    SearchByRawQuery (result.url_entities / media_entities2).
    """
    links = []
    ent = legacy.get("entities") or {}
    for u in list(ent.get("urls") or []) + list(result.get("url_entities") or []):   # внешние страницы
        links += [u.get("url"), u.get("expanded_url")]
    media = (list(ent.get("media") or []) + list((legacy.get("extended_entities") or {}).get("media") or [])
             + list(result.get("media_entities2") or []))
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
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        return datetime.strptime(raw, "%a %b %d %H:%M:%S +0000 %Y").strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_ms(ms) -> str:
    """created_at_ms (мс с 1970, UTC) → ISO8601, формат тот же, что у _fmt_date."""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _first(*vals):
    """Первое значение, которое есть в API (0 и False — это значения; None и "" — нет)."""
    for v in vals:
        if v is not None and v != "":
            return v
    return None


def _iso_any(v) -> Optional[str]:
    """Дата аккаунта в любом из форматов X → ISO8601 UTC с Z; None, если не разобрать."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        return _fmt_ms(v)
    if isinstance(v, str) and "T" in v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            return None
    try:
        return datetime.strptime(v, "%a %b %d %H:%M:%S %z %Y").astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return None


def user_summary(ur: dict) -> Optional[str]:
    """Поле summary для коллектора: СТРОКА json.dumps с метаданными автора, только то, что реально есть в ответе X
    (нет значения — ключ не пишем). Понимает новую схему (relationship_counts, avatar, profile_bio, verification)
    и старую (legacy.*). None, если ничего нет."""
    legacy = ur.get("legacy") or {}
    core   = ur.get("core") or {}
    rc     = ur.get("relationship_counts") or {}
    ver    = ur.get("verification") or {}
    fields = {
        "user_followers_count": _first(rc.get("followers"), legacy.get("followers_count")),
        "user_following_count": _first(rc.get("following"), legacy.get("friends_count")),
        "user_created_at":      _iso_any(_first(core.get("created_at"), core.get("created_at_ms"), legacy.get("created_at"))),
        "profile_image_url":    _first((ur.get("avatar") or {}).get("image_url"), legacy.get("profile_image_url_https")),
        "user_description":     _first((ur.get("profile_bio") or {}).get("description"), legacy.get("description")),
        "user_verified":        _first(ver.get("verified"), ver.get("is_verified"), legacy.get("verified"), ur.get("is_verified")),
        "user_blue_verified":   _first(ver.get("is_blue_verified"), ur.get("is_blue_verified")),
    }
    fields = {k: v for k, v in fields.items() if v is not None}
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":")) if fields else None


def _parse_tweet(ic: dict) -> Optional[dict]:
    """Парсит itemContent в унифицированный tweet dict. None если не подходит.

    Новая схема (SearchByRawQuery): __typename, details.full_text / created_at_ms, counts.*,
    reply_to_results.rest_id, core.user_results.result.core.screen_name.
    Старая схема (legacy.*) остаётся как запасной путь.
    """
    kind = ic.get("__typename") or ic.get("itemType")
    if kind != "TimelineTweet":
        return None
    if ic.get("promotedMetadata") or ic.get("promoted_metadata"):
        return None  # Реклама

    result = (ic.get("tweet_results") or {}).get("result") or {}
    if not result:
        return None

    # TweetWithVisibilityResults — разворачиваем
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = result.get("tweet") or {}

    typename = result.get("__typename", "")
    if not typename or typename in ("TweetTombstone", "TweetUnavailable"):
        return None

    legacy  = result.get("legacy") or {}
    details = result.get("details") or {}
    counts  = result.get("counts") or {}
    if not legacy and not details:
        return None

    # Только реплаи
    parent_id = (
        (result.get("reply_to_results") or {}).get("rest_id")
        or legacy.get("in_reply_to_status_id_str")
        or ""
    )
    if not parent_id:
        if not ALLOW_POSTS:
            return None

    # Не берём ретвиты
    text = (details.get("full_text") or legacy.get("full_text") or "").strip()
    if not text or text.startswith("RT @"):
        return None

    tweet_id = result.get("rest_id") or legacy.get("id_str") or ""
    if not tweet_id:
        return None
    if not parent_id:
        parent_id = tweet_id          # пост (не reply): external_parent_id = external_id

    if _dedup(tweet_id):
        return None  # Дубликат

    # Автор
    ur = ((result.get("core") or {}).get("user_results") or {}).get("result") or {}
    if ur.get("__typename") == "UserUnavailable":
        return None

    uid         = ur.get("rest_id", "")
    screen_name = (
        (ur.get("core") or {}).get("screen_name", "")
        or (ur.get("legacy") or {}).get("screen_name", "")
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
            content = text + " -- " + " ".join(extra)

    # Дата: новая схема — created_at_ms, старая — legacy.created_at
    if details.get("created_at_ms"):
        created = _fmt_ms(details["created_at_ms"])
    else:
        created = _fmt_date(legacy.get("created_at", ""))

    out = {
        "content":            content,
        "_plain":             text,     # служебное (в коллектор не уходит): текст без дописанных ссылок
        "author":             author_hash,
        "username":           screen_name,
        "created_at":         created,
        "url":                own_url,
        "external_id":        tweet_id,
        "external_parent_id": parent_id,
        "title":              "",       # для X — пустая строка (формат коллектора)
        "domain":             "x.com",
    }
    summary = user_summary(ur)
    if summary:
        out["summary"] = summary        # СТРОКА json.dumps, не объект
    return out


def _item_content(item: dict) -> dict:
    """itemContent новой схемы лежит в item["content"], старой — в item["itemContent"]."""
    return item.get("itemContent") or item.get("content") or {}


def _is_bottom_cursor(content: dict) -> bool:
    return (content.get("cursorType") or content.get("cursor_type")) == "Bottom"


def _walk_instructions(instructions: list) -> tuple[list, Optional[str]]:
    """
    Обходит instructions GraphQL ответа (старая схема: type/entryType/itemContent,
    новая: __typename/entry_id/content).
    Возвращает (tweets, next_cursor).
    """
    tweets      = []
    next_cursor = None

    for instr in instructions:
        itype = instr.get("type") or instr.get("__typename") or ""

        if itype == "TimelineAddEntries":
            for entry in instr.get("entries", []):
                content = entry.get("content", {})
                etype   = content.get("entryType") or content.get("__typename") or ""

                # Курсор для пагинации
                if etype == "TimelineTimelineCursor":
                    if _is_bottom_cursor(content):
                        next_cursor = content.get("value")
                    continue

                if etype == "TimelineTimelineItem":
                    t = _parse_tweet(_item_content(content))
                    if t:
                        tweets.append(t)

                elif etype == "TimelineTimelineModule":
                    # Модуль = цепочка беседы (в Top); реплаи из неё берём так же, как одиночные
                    for iw in content.get("items", []):
                        t = _parse_tweet(_item_content(iw.get("item", {})))
                        if t:
                            tweets.append(t)

        elif itype == "TimelineReplaceEntry":
            # Обновлённый курсор
            content = (instr.get("entry") or {}).get("content", {})
            etype   = content.get("entryType") or content.get("__typename") or ""
            if etype == "TimelineTimelineCursor" and _is_bottom_cursor(content):
                next_cursor = content.get("value")

    return tweets, next_cursor


# Ошибки GraphQL, после которых аккаунту нечего делать: код X → пометка для панели/логов
_AUTH_ERROR_CODES = {326: "locked", 64: "suspended", 141: "suspended", 32: "bad_token", 215: "bad_token", 89: "bad_token"}


def auth_error_hint(data) -> str:
    """Новый API отвечает на закрытый аккаунт HTTP 200 + errors[] (а не 401/403).
    → "locked" / "suspended" / "bad_token", либо "" если ошибок авторизации нет."""
    if not isinstance(data, dict):
        return ""
    for err in data.get("errors") or []:
        if not isinstance(err, dict):
            continue
        code = err.get("code") or (err.get("extensions") or {}).get("code")
        if code in _AUTH_ERROR_CODES:
            return _AUTH_ERROR_CODES[code]
        msg = str(err.get("message") or "").lower()       # ошибки без кода: узнаём по тексту
        if "denysuspended" in msg or "account is suspended" in msg:
            return "suspended"
        if "temporarily locked" in msg:
            return "locked"
    return ""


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
