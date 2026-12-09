"""
telemetry.py — лёгкая телеметрия парсера для панели (dashboard.sh).

Что пишется в общую папку STATUS_DIR (по умолчанию /app/status, на хосте ./status):
  parser_N.json            — состояние парсера (обновляется каждые ~5 с, это же «пульс»);
  sent/N/<bucket>          — построчно «<ts_ms> <external_id>» для каждого твита, который коллектор
                             принял (2xx). Файлы по 10-минутным корзинам, старше 2 часов удаляются.
Панель читает эти файлы, дедуплицирует external_id между всеми аккаунтами и считает
«уникальные комментарии» за 10/30/60 минут.

Если STATUS_DIR недоступна для записи — телеметрия молча отключается, парсер работает как обычно.
"""
import asyncio
import json
import logging
import os
import time
from collections import deque
from pathlib import Path

log = logging.getLogger(__name__)

BUCKET_SEC = 600           # одна корзина файла с отправленными id
RETAIN_SEC = 7200          # сколько хранить историю отправок
FLUSH_EVERY_SEC = 5
WORKING_SEC = int(os.getenv("STATUS_WORKING_SEC", "180"))    # «работает», если за это время были твиты
THROTTLE_SEC = int(os.getenv("STATUS_THROTTLE_SEC", "1200"))  # 429 в пределах этого окна = «в лимите»
AUTH_STRIKES = 3           # подряд 401/403 → аккаунт считается нерабочим
MAX_BUF = 200_000


class Telemetry:
    def __init__(self, index: int, base_dir: str | None = None):
        self.index = index
        self.base = Path(base_dir or os.getenv("STATUS_DIR", "/app/status"))
        self.enabled = True
        self.t_start = time.time()
        self.info: dict = {}

        self.last_ok = 0.0          # последний HTTP 200
        self.last_tweets = 0.0      # последний 200 с твитами
        self.last_429 = 0.0
        self.last_error = ""
        self.last_error_ts = 0.0
        self.consec_auth = 0
        self.quiet_until = 0.0     # до этого момента (unix) аккаунт спит по тихим часам
        self.last_auth_status = 0
        self.auth_hint = ""
        self.fatal_msg = ""

        self.n = {"requests": 0, "ok": 0, "empty": 0, "r429": 0, "errors": 0,
                  "sent": 0, "rejected": 0, "collector_errors": 0,
                  "dup_skipped": 0, "old_skipped": 0,
                  "short_skipped": 0, "fetched": 0}
        self.page_avg = None          # средний размер страницы выдачи (твитов в ответе)
        self._ages: deque = deque(maxlen=600)     # (ts, возраст твита в секундах на момент захвата)
        self._buf: list[tuple[float, str]] = []
        self._last_cleanup_bucket = 0

        try:
            (self.base / "sent" / str(index)).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.enabled = False
            log.warning(f"telemetry: {self.base} недоступна ({e}) — панель для этого парсера отключена")

    # ── события ──────────────────────────────────────────
    def set_info(self, **kw):
        self.info.update({k: v for k, v in kw.items() if v is not None})

    def search_ok(self, n_tweets: int):
        now = time.time()
        self.n["requests"] += 1
        self.last_ok = now
        self.consec_auth = 0
        if n_tweets > 0:
            self.n["ok"] += 1
            self.last_tweets = now
            self.page_avg = n_tweets if self.page_avg is None else 0.9 * self.page_avg + 0.1 * n_tweets
        else:
            self.n["empty"] += 1

    def search_429(self):
        self.n["requests"] += 1
        self.n["r429"] += 1
        self.last_429 = time.time()

    def search_error(self, kind, hint=None):
        """kind: HTTP-статус (int) или строка ('timeout', 'network'). hint: 'suspended' / 'locked'."""
        self.n["requests"] += 1
        self.n["errors"] += 1
        self.last_error = f"HTTP {kind}" if isinstance(kind, int) else str(kind)
        self.last_error_ts = time.time()
        if kind in (401, 403):
            self.consec_auth += 1
            self.last_auth_status = kind
            self.auth_hint = hint or ""

    def sent(self, external_id):
        self.n["sent"] += 1
        if external_id and len(self._buf) < MAX_BUF:
            self._buf.append((time.time(), str(external_id)))

    def captured(self, age_sec: float):
        """Твит взят этим парсером (прошёл фильтры и замок) — запоминаем его возраст."""
        self._ages.append((time.time(), float(age_sec)))

    def dup(self):
        self.n["dup_skipped"] += 1

    def old(self, n: int = 1):
        self.n["old_skipped"] += n

    def short(self, n: int = 1):
        self.n["short_skipped"] += n

    def fetched(self, n: int):
        """Сколько твитов X вернул в ответе (до всех фильтров)."""
        self.n["fetched"] += n

    def rejected(self):
        self.n["rejected"] += 1

    def collector_error(self):
        self.n["collector_errors"] += 1

    def fatal(self, msg: str):
        self.fatal_msg = msg
        self.flush()

    # ── состояние ────────────────────────────────────────
    def state(self, now: float | None = None):
        now = now or time.time()
        if self.fatal_msg:
            return "error", self.fatal_msg
        if self.quiet_until and now < self.quiet_until:
            return "quiet", "тихие часы до " + time.strftime("%H:%M", time.localtime(self.quiet_until))
        if self.consec_auth >= AUTH_STRIKES:
            what = f"{self.auth_hint} " if self.auth_hint else ""
            return "auth", f"{what}HTTP {self.last_auth_status} ×{self.consec_auth}"
        if self.last_tweets and now - self.last_tweets <= WORKING_SEC:
            return "ok", ""
        if self.last_429 and now - self.last_429 <= THROTTLE_SEC and self.last_429 >= self.last_ok:
            return "throttled", "лимит 429"
        if self.last_ok and now - self.last_ok <= WORKING_SEC:
            return "empty", "ответы без твитов"
        if not self.last_ok and now - self.t_start < 120:
            return "starting", ""
        return "error", self.last_error or "нет успешных ответов"

    def _age_stats(self, now: float, window: float = 300.0):
        ages = sorted(a for ts, a in self._ages if now - ts <= window)
        if not ages:
            return None, None
        return ages[len(ages) // 2], ages[min(len(ages) - 1, int(len(ages) * 0.9))]

    def snapshot(self, final: bool = False) -> dict:
        now = time.time()
        st, reason = self.state(now)
        p50, p90 = self._age_stats(now)
        if final and not self.fatal_msg:
            st, reason = "stopped", "парсер остановлен"
        return {
            "v": 1, "index": self.index, "ts": now, "started": self.t_start,
            "state": st, "reason": reason,
            "last_ok": self.last_ok, "last_tweets": self.last_tweets, "last_429": self.last_429,
            "last_error": self.last_error, "last_error_ts": self.last_error_ts,
            "counters": dict(self.n),
            "age_p50": p50, "age_p90": p90,
            "page_avg": round(self.page_avg, 1) if self.page_avg else None,
            **self.info,
        }

    # ── запись на диск ───────────────────────────────────
    def flush(self, final: bool = False):
        if not self.enabled:
            return
        try:
            self._flush_sent()
            tmp = self.base / f".parser_{self.index}.tmp"
            tmp.write_text(json.dumps(self.snapshot(final), ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.base / f"parser_{self.index}.json")
        except Exception as e:
            log.debug(f"telemetry flush: {e}")

    def _flush_sent(self):
        if not self._buf:
            return
        buf, self._buf = self._buf, []
        groups: dict[int, list[str]] = {}
        for ts, tid in buf:
            groups.setdefault(int(ts // BUCKET_SEC) * BUCKET_SEC, []).append(f"{int(ts * 1000)} {tid}\n")
        d = self.base / "sent" / str(self.index)
        for bucket, lines in groups.items():
            with open(d / str(bucket), "a", encoding="utf-8") as f:
                f.write("".join(lines))
        cur = max(groups)
        if cur != self._last_cleanup_bucket:
            self._last_cleanup_bucket = cur
            for p in d.iterdir():
                try:
                    if int(p.name) < time.time() - RETAIN_SEC:
                        p.unlink()
                except (ValueError, OSError):
                    pass

    async def run(self):
        try:
            while True:
                await asyncio.sleep(FLUSH_EVERY_SEC)
                self.flush()
        except asyncio.CancelledError:
            raise
