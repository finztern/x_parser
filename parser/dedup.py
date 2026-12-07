"""
dedup.py — общий для всех парсеров «замок» на твит: кто первый взял external_id, тот и отправляет.

Работает через общую папку STATUS_DIR (на хосте ./status), без отдельного сервиса:
  claims/<минута создания твита>/<external_id>  — файл создаётся атомарно (O_CREAT|O_EXCL),
  второму парсеру создать тот же файл не удастся → он пропускает твит (дубль).
Минута берётся из самого ID (snowflake), поэтому все парсеры одинаково раскладывают один и тот же твит.
Корзины старше 15 минут удаляются.

Если папка недоступна — дедупликация молча отключается (парсер отправляет всё, как раньше).
Если отправка в коллектор не удалась — замок снимается (release), и твит сможет отправить другой парсер.
"""
import logging
import os
import shutil
import time
from pathlib import Path

log = logging.getLogger(__name__)

TWITTER_EPOCH_MS = 1288834974657
KEEP_MINUTES = 15


class Claims:
    def __init__(self, base_dir: str | None = None, enabled: bool = True):
        self.base = Path(base_dir or os.getenv("STATUS_DIR", "/app/status")) / "claims"
        self.enabled = enabled
        self._made: set[int] = set()
        self._errors = 0
        self._last_cleanup = 0.0
        if enabled:
            try:
                self.base.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                self.enabled = False
                log.warning(f"dedup: {self.base} недоступна ({e}) — дедупликация отключена")

    @staticmethod
    def _minute(tweet_id: str) -> int:
        try:
            return ((int(tweet_id) >> 22) + TWITTER_EPOCH_MS) // 60000
        except ValueError:
            return int(time.time() // 60)

    def _path(self, tweet_id: str) -> Path:
        return self.base / str(self._minute(tweet_id)) / str(tweet_id)

    def claim(self, tweet_id) -> bool:
        """True — ты первый (отправляй). False — твит уже взял другой парсер (дубль)."""
        if not self.enabled or not tweet_id:
            return True
        tid = str(tweet_id)
        path = self._path(tid)
        self._maybe_cleanup()
        for attempt in (0, 1):
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
                return True
            except FileExistsError:
                return False
            except FileNotFoundError:
                if attempt:
                    break
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    break
            except OSError:
                break
        self._errors += 1
        if self._errors >= 20:
            self.enabled = False
            log.warning("dedup: слишком много ошибок файловой системы — дедупликация отключена")
        return True

    def release(self, tweet_id):
        if not self.enabled or not tweet_id:
            return
        try:
            self._path(str(tweet_id)).unlink()
        except OSError:
            pass

    def _maybe_cleanup(self):
        now = time.time()
        if now - self._last_cleanup < 60:
            return
        self._last_cleanup = now
        limit = int(now // 60) - KEEP_MINUTES
        try:
            for d in self.base.iterdir():
                if d.name.isdigit() and int(d.name) < limit:
                    shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
