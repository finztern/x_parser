"""
workers.py — асинхронные воркеры парсинга.

Архитектура:
  SearchWorker  — основной, крутится непрерывно
                  ротирует запросы: main_query → topic_queries
  HomeWorker    — периодически, каждые HOME_INTERVAL секунд
  Orchestrator  — запускает всё, управляет очередью вывода

Все воркеры кладут найденные реплаи в asyncio.Queue.
"""
import asyncio
import logging
import os
import random
import time
from typing import Optional

from client import TwitterClient
from endpoints import (
    search_timeline_params, home_latest_timeline_params,
    url_search, url_home_latest,
    MAIN_QUERY, ROTATION_QUERIES,
)
from extractors import extract_search_timeline, extract_home_timeline
from humanizer import human_delay, between_sessions, jitter

log = logging.getLogger(__name__)

MAX_TWEET_AGE_SEC = int(os.getenv("MAX_TWEET_AGE_SEC", "300"))
HOME_INTERVAL_SEC = int(os.getenv("HOME_INTERVAL_SEC", "300"))   # 5 минут
MAX_PAGES_PER_RUN = int(os.getenv("MAX_PAGES_PER_RUN", "3"))     # Страниц пагинации за 1 запрос


class SearchWorker:
    """
    Основной воркер. Схема одного цикла:
      1. Выбирает запрос (основной или ротационный)
      2. Делает несколько страниц пагинации
      3. Если твиты устаревают — переходит к следующему запросу
      4. Человеческая пауза между циклами
    """

    def __init__(self, client: TwitterClient, queue: asyncio.Queue):
        self._client = client
        self._queue  = queue
        self._round  = 0
        self._total  = 0

    async def run(self):
        log.info("🔍 SearchWorker запущен")
        while True:
            try:
                self._round += 1
                query = self._pick_query()
                log.info(f"[search #{self._round}] запрос: {query[:60]}")
                count = await self._run_query(query)
                self._total += count
                log.debug(f"[search] +{count} реплаев | итого: {self._total}")
                await between_sessions(base=5.0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"[search] Ошибка: {e}", exc_info=True)
                await asyncio.sleep(30)

    def _pick_query(self) -> str:
        """Каждые 5 кругов берём ротационный запрос, иначе основной."""
        if self._round % 5 == 0 and ROTATION_QUERIES:
            return random.choice(ROTATION_QUERIES)
        return MAIN_QUERY

    async def _run_query(self, query: str) -> int:
        """Выполняет запрос с пагинацией. Возвращает кол-во найденных реплаев."""
        cursor    = None
        found     = 0
        stale_hit = False

        for page in range(MAX_PAGES_PER_RUN):
            params = search_timeline_params(query, count=40, cursor=cursor)
            data   = await self._client.get(url_search(), params, endpoint_key="search")

            if data is None:
                break

            tweets, cursor = extract_search_timeline(data)

            if not tweets:
                log.debug(f"[search] Страница {page+1}: нет твитов")
                break

            for tweet in tweets:
                age = _tweet_age(tweet)
                if age is not None and age > MAX_TWEET_AGE_SEC:
                    stale_hit = True
                else:
                    await self._queue.put(tweet)
                    found += 1

            log.debug(f"[search] Страница {page+1}: {len(tweets)} твитов, cursor={bool(cursor)}")

            if stale_hit or not cursor:
                break

            # Пауза между страницами пагинации (человекоподобно)
            await human_delay(base=2.0)

        return found


class HomeWorker:
    """
    Периодически открывает домашнюю ленту и собирает реплаи из неё.
    Имитирует "поглядел на ленту между поисками".
    """

    def __init__(self, client: TwitterClient, queue: asyncio.Queue):
        self._client     = client
        self._queue      = queue
        self._last_run   = 0.0
        self._total      = 0

    def is_due(self) -> bool:
        return (time.monotonic() - self._last_run) >= HOME_INTERVAL_SEC

    async def run_once(self):
        log.info("🏠 HomeWorker: открываем домашнюю ленту")
        self._last_run = time.monotonic()

        cursor = None
        found  = 0

        # Берём 1-2 страницы с домашней ленты
        pages = random.randint(1, 2)
        for page in range(pages):
            params = home_latest_timeline_params(count=40, cursor=cursor)
            data   = await self._client.get(url_home_latest(), params, endpoint_key="home")

            if data is None:
                break

            tweets, cursor = extract_home_timeline(data)

            for tweet in tweets:
                await self._queue.put(tweet)
                found += 1

            log.debug(f"[home] Страница {page+1}: {len(tweets)} твитов")

            if not cursor:
                break
            await human_delay(base=2.5)

        self._total += found
        log.info(f"🏠 HomeWorker: +{found} реплаев | итого: {self._total}")
        await between_sessions(base=6.0)


def _tweet_age(tweet: dict) -> Optional[float]:
    """Возраст твита в секундах. None если нельзя распарсить дату."""
    from datetime import datetime, timezone
    created_at = tweet.get("created_at", "")
    if not created_at:
        return None
    try:
        raw = created_at.replace("Z", "+00:00")
        dt  = datetime.fromisoformat(raw).astimezone(timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return None
