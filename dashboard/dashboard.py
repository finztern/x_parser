#!/usr/bin/env python3
"""
dashboard.py — живая панель парсеров (только стандартная библиотека Python).

Читает папку status/, которую пишут парсеры (parser/telemetry.py):
  parser_N.json     — состояние каждого аккаунта;
  sent/N/<bucket>   — ID твитов, принятых коллектором.
Считает уникальные (по external_id, между ВСЕМИ аккаунтами) комментарии за 10/30/60 минут.

Запуск:  ./dashboard.sh            (живая панель, q — выход, f — таблица аккаунтов)
         ./dashboard.sh --once     (один кадр и выход)
         ./dashboard.sh --json     (метрики в JSON — для скриптов/алертов)
"""
import argparse
import atexit
import json
import os
import re
import select
import shutil
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

try:
    import termios
    import tty
except ImportError:  # Windows
    termios = tty = None

BUCKET_SEC = 600
COUNTER_KEYS = ("sent", "rejected", "collector_errors", "dup_skipped", "old_skipped",
                "short_skipped", "fetched", "requests", "r429")
RATE_PER_ACCOUNT = 50 / 893.0     # лимит SearchTimeline: 50 запросов за 15 минут на аккаунт
STALE_SEC = 30            # нет обновления статуса дольше → «нет пульса»
WINDOWS = (10, 30, 60)    # минуты
KEEP_SEC = 3600 + 120

USE_COLOR = True
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# ───────────────────────── данные ─────────────────────────
class Store:
    def __init__(self, status_dir: Path, compose: Path | None):
        self.dir = status_dir
        self.expected = self._expected(compose)
        self.offsets: dict[Path, int] = {}
        self.first_seen: dict[str, int] = {}     # external_id -> ts_ms первой отправки
        self.sends: list[tuple[int, int]] = []   # (ts_ms, parser_idx) — все отправки, с дублями
        self.data_start: int | None = None
        self.snaps: dict[int, dict] = {}
        self.prev_counters: dict[int, tuple[int, int]] = {}
        self.hist: deque = deque()               # (ts, parser_idx, {счётчик: прирост}) за последние 5 минут
        self._last_prune = 0.0
        self.reads = 0
        self.first_read_ts = None

    @staticmethod
    def _expected(compose):
        if not compose or not compose.exists():
            return []
        txt = compose.read_text(encoding="utf-8", errors="replace")
        return sorted({int(m) for m in re.findall(r"^  parser_(\d+):\s*$", txt, flags=re.M)})

    # ── чтение ──
    def refresh(self, now: float):
        self.reads += 1
        if self.first_read_ts is None:
            self.first_read_ts = now
        self._load_snaps(now)
        self._ingest(now)
        if now - self._last_prune > 30:
            self._prune(now)
            self._last_prune = now

    def _load_snaps(self, now):
        snaps = {}
        for p in self.dir.glob("parser_*.json"):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                snaps[int(d.get("index") or re.search(r"(\d+)", p.stem).group(1))] = d
            except Exception:
                continue
        self.snaps = snaps
        for idx, d in snaps.items():          # дельты счётчиков (за последние 5 минут)
            c = d.get("counters", {})
            cur = {k: int(c.get(k, 0)) for k in COUNTER_KEYS}
            cur["fail"] = int(c.get("rejected", 0)) + int(c.get("collector_errors", 0))
            prev = self.prev_counters.get(idx)
            if prev is not None:
                delta = {k: (cur[k] - prev[k] if cur[k] >= prev[k] else cur[k]) for k in cur}   # рестарт → счётчик с нуля
                if any(delta.values()):
                    self.hist.append((now, idx, delta))
            self.prev_counters[idx] = cur
        while self.hist and self.hist[0][0] < now - 300:
            self.hist.popleft()

    def _sum(self, key, idxs=None):
        return sum(d.get(key, 0) for _, i, d in self.hist if idxs is None or i in idxs)

    def _ingest(self, now):
        sent_dir = self.dir / "sent"
        if not sent_dir.is_dir():
            return
        cutoff_ms = int((now - KEEP_SEC) * 1000)
        for d in sent_dir.iterdir():
            if not d.is_dir() or not d.name.isdigit():
                continue
            idx = int(d.name)
            for f in d.iterdir():
                if not f.name.isdigit() or int(f.name) + BUCKET_SEC < now - KEEP_SEC:
                    continue
                try:
                    off = self.offsets.get(f, 0)
                    if f.stat().st_size <= off:
                        continue
                    with open(f, "rb") as fh:
                        fh.seek(off)
                        data = fh.read()
                except OSError:
                    continue
                end = data.rfind(b"\n")
                if end < 0:
                    continue
                self.offsets[f] = off + end + 1
                for line in data[:end + 1].splitlines():
                    try:
                        ts_s, tid = line.split(b" ", 1)
                        ts = int(ts_s)
                    except ValueError:
                        continue
                    if ts < cutoff_ms:
                        continue
                    tid = tid.decode("utf-8", "replace")
                    self.sends.append((ts, idx))
                    old = self.first_seen.get(tid)
                    if old is None or ts < old:
                        self.first_seen[tid] = ts
                    if self.data_start is None or ts < self.data_start:
                        self.data_start = ts

    def _prune(self, now):
        cutoff = int((now - KEEP_SEC) * 1000)
        self.sends = [e for e in self.sends if e[0] >= cutoff]
        self.first_seen = {k: v for k, v in self.first_seen.items() if v >= cutoff}
        self.offsets = {p: o for p, o in self.offsets.items() if p.exists()}

    # ── метрики ──
    def metrics(self, now: float) -> dict:
        now_ms = int(now * 1000)
        span_total = (now_ms - self.data_start) / 1000 if self.data_start else 0
        windows = []
        for w in WINDOWS:
            cut = now_ms - w * 60_000
            uniq = sum(1 for t in self.first_seen.values() if t >= cut)
            total = sum(1 for ts, _ in self.sends if ts >= cut)
            span = min(w * 60, max(1.0, span_total)) if self.data_start else 0
            windows.append({
                "minutes": w, "unique": uniq, "total_sends": total,
                "per_sec": uniq / span if span else 0.0,
                "per_min": uniq / span * 60 if span else 0.0,
                "dup_ratio": (1 - uniq / total) if total else 0.0,
                "span_sec": span, "partial": span_total < w * 60 - 30,
            })
        bins = [0] * 60
        for t in self.first_seen.values():
            age_min = (now_ms - t) // 60_000
            if 0 <= age_min < 60:
                bins[59 - age_min] += 1
        last60 = sum(1 for t in self.first_seen.values() if t >= now_ms - 60_000)
        cut10 = now_ms - 600_000
        per_idx: dict[int, int] = {}
        for ts, idx in self.sends:
            if ts >= cut10:
                per_idx[idx] = per_idx.get(idx, 0) + 1

        accounts = {}
        for idx in sorted(set(self.expected) | set(self.snaps)):
            accounts[idx] = self._account(idx, now, per_idx.get(idx, 0))
        counts: dict[str, int] = {}
        for a in accounts.values():
            counts[a["state"]] = counts.get(a["state"], 0) + 1
        working = counts.get("ok", 0) + counts.get("throttled", 0)

        ok5, fail5 = self._sum("sent"), self._sum("fail")

        alive = [a for a in accounts.values() if a["state"] in ("ok", "throttled")]
        p50s = sorted(a["age_p50"] for a in alive if a.get("age_p50") is not None)
        p90s = sorted(a["age_p90"] for a in alive if a.get("age_p90") is not None)
        f_sent, f_dup, f_old = self._sum("sent"), self._sum("dup_skipped"), self._sum("old_skipped")
        req_per_s = sum(1.0 / a["interval"] for a in alive if a.get("interval"))
        queues = [a for a in alive if a.get("queue")]
        polling = {
            "sent_5m": f_sent, "dup_5m": f_dup, "old_5m": f_old,
            "overlap": f_dup / (f_sent + f_dup) if (f_sent + f_dup) else None,
            "old_share": f_old / (f_sent + f_dup + f_old) if (f_sent + f_dup + f_old) else None,
            "age_p50": p50s[len(p50s) // 2] if p50s else None,
            "age_p90": p90s[len(p90s) // 2] if p90s else None,
            "age_p90_max": p90s[-1] if p90s else None,
            "req_per_s": req_per_s,
            "queue": max((a["queue"] for a in queues), default=0),
            "delta": next((a["delta"] for a in queues), None),
            "cadence": next((a["cadence"] for a in queues), "off"),
        }
        span = min(300.0, now - self.first_read_ts) if (self.hist and self.first_read_ts) else 0
        fetched = self._sum("fetched")
        pages = [a["page"] for a in alive if a.get("page")]
        page = sorted(pages)[len(pages) // 2] if pages else None
        n_alive = len(alive)
        funnel = {
            "span": span, "ready": span >= 20 and fetched > 0, "alive": n_alive,
            "req_rate": self._sum("requests") / span if span else 0.0,
            "req_max": n_alive * RATE_PER_ACCOUNT,
            "r429_share": self._sum("r429") / max(1, self._sum("requests")),
            "fetched_rate": fetched / span if span else 0.0,
            "page_avg": page,
            "old": self._sum("old_skipped") / fetched if fetched else 0.0,
            "short": self._sum("short_skipped") / fetched if fetched else 0.0,
            "dup": self._sum("dup_skipped") / fetched if fetched else 0.0,
            "sent": self._sum("sent") / fetched if fetched else 0.0,
            "sent_rate": self._sum("sent") / span if span else 0.0,
            "ceiling": n_alive * RATE_PER_ACCOUNT * (page or 20),
            "max_age": next((a["max_age"] for a in alive if a.get("max_age")), None),
            "count": next((a["count"] for a in alive if a.get("count")), None),
        }
        groups = {}
        for idx, a in accounts.items():
            if a["state"] in ("ok", "throttled") and a.get("query") is not None:
                g = groups.setdefault(a.get("qgroup") or 0, {"query": a["query"], "idxs": []})
                g["idxs"].append(idx)
        for g in groups.values():
            idxs = set(g["idxs"])
            sent, dup = self._sum("sent", idxs), self._sum("dup_skipped", idxs)
            g.update(accounts=len(idxs), sent_rate=sent / span if span else 0.0,
                     dup_share=dup / (sent + dup) if (sent + dup) else 0.0,
                     fetched_rate=self._sum("fetched", idxs) / span if span else 0.0)
            del g["idxs"]
        return {
            "groups": groups,
            "funnel": funnel,
            "polling": polling,
            "ts": now, "windows": windows, "per_minute_bins": bins, "last_60s_unique": last60,
            "accounts": accounts, "counts": counts, "working": working, "total_accounts": len(accounts),
            "collector": {"ok_5m": ok5, "fail_5m": fail5, "warm": self.reads >= 2},
            "span_total_sec": span_total,
        }

    def _account(self, idx, now, sends10):
        s = self.snaps.get(idx)
        if not s:
            return {"state": "missing", "reason": "нет данных (не запущен?)", "sends10": 0}
        age = now - float(s.get("ts", 0))
        state, reason = s.get("state", "error"), s.get("reason", "")
        if state != "stopped" and age > STALE_SEC:
            state, reason = "offline", f"нет пульса {fmt_ago(age)}"
        c = s.get("counters", {})
        return {
            "state": state, "reason": reason, "age": age, "sends10": sends10,
            "cc": s.get("cc") or "—", "mode": s.get("mode", "?"), "chrome": s.get("chrome"),
            "last_tweets_ago": (now - s["last_tweets"]) if s.get("last_tweets") else None,
            "r429": c.get("r429", 0), "errors": c.get("errors", 0), "sent": c.get("sent", 0),
            "uptime": now - float(s.get("started", now)),
            "interval": s.get("interval"), "queue": s.get("queue"), "delta": s.get("delta"),
            "cadence": s.get("cadence", "off"), "age_p50": s.get("age_p50"), "age_p90": s.get("age_p90"),
            "page": s.get("page_avg"), "max_age": s.get("max_age"), "count": s.get("count"),
            "qgroup": s.get("qgroup"), "query": s.get("query"),
        }


# ───────────────────────── оформление ─────────────────────────
def c(code, s):
    return f"\x1b[{code}m{s}\x1b[0m" if USE_COLOR else str(s)


def fg(n, s):
    return f"\x1b[38;5;{n}m{s}\x1b[0m" if USE_COLOR else str(s)


def bold(s):
    return c("1", s)


def dim(s):
    return fg(244, s)


def vlen(s):
    return len(ANSI_RE.sub("", s))


def vclip(s, n):
    out, vis, i = [], 0, 0
    while i < len(s) and vis < n:
        m = ANSI_RE.match(s, i)
        if m:
            out.append(m.group(0))
            i = m.end()
        else:
            out.append(s[i])
            vis += 1
            i += 1
    res = "".join(out)
    return res + ("\x1b[0m" if USE_COLOR and res != s else "")


def pad(s, n, align="l"):
    s = vclip(s, n)
    gap = n - vlen(s)
    if gap <= 0:
        return s
    return s + " " * gap if align == "l" else (" " * gap + s if align == "r" else " " * (gap // 2) + s + " " * (gap - gap // 2))


def box(title, body, width, color=39):
    inner = width - 2
    t = f" {title} "
    top = fg(color, "╭─") + bold(fg(color, t)) + fg(color, "─" * max(0, inner - 1 - vlen(t)) + "╮")
    out = [top]
    for line in body:
        out.append(fg(color, "│") + pad(" " + line, inner) + fg(color, "│"))
    out.append(fg(color, "╰" + "─" * inner + "╯"))
    return out


def side_by_side(a, b, gap=1):
    h = max(len(a), len(b))
    wa = vlen(a[0]) if a else 0
    wb = vlen(b[0]) if b else 0
    a = a + [" " * wa] * (h - len(a))
    b = b + [" " * wb] * (h - len(b))
    return [x + " " * gap + y for x, y in zip(a, b)]


def num(n):
    return f"{int(n):,}".replace(",", " ")


def fmt_ago(sec):
    sec = int(sec)
    if sec < 60:
        return f"{sec}с"
    if sec < 3600:
        return f"{sec // 60}м"
    if sec < 86400:
        return f"{sec // 3600}ч {sec % 3600 // 60}м"
    return f"{sec // 86400}д"


FONT = {
    "0": ["███", "█ █", "█ █", "█ █", "███"], "1": [" █ ", "██ ", " █ ", " █ ", "███"],
    "2": ["███", "  █", "███", "█  ", "███"], "3": ["███", "  █", "███", "  █", "███"],
    "4": ["█ █", "█ █", "███", "  █", "  █"], "5": ["███", "█  ", "███", "  █", "███"],
    "6": ["███", "█  ", "███", "█ █", "███"], "7": ["███", "  █", "  █", "  █", "  █"],
    "8": ["███", "█ █", "███", "█ █", "███"], "9": ["███", "█ █", "███", "  █", "███"],
    "/": ["  █", "  █", " █ ", "█  ", "█  "], ".": [" ", " ", " ", " ", "█"], " ": [" ", " ", " ", " ", " "],
}


def bigtext(text, color):
    rows = ["", "", "", "", ""]
    for ch in text:
        g = FONT.get(ch, FONT[" "])
        for i in range(5):
            rows[i] += g[i] + " "
    return [fg(color, r) for r in rows]


STATE = {   # state: (символ, цвет, подпись)
    "ok": ("●", 46, "работает"), "throttled": ("●", 45, "в лимите"),
    "starting": ("●", 75, "запуск"), "empty": ("●", 220, "пустые ответы"),
    "auth": ("●", 196, "авторизация"), "error": ("●", 196, "ошибка"),
    "stopped": ("○", 208, "остановлен"), "offline": ("○", 160, "нет пульса"),
    "missing": ("○", 240, "нет данных"),
}


def dot(state):
    sym, col, _ = STATE.get(state, ("?", 244, state))
    return fg(col, sym)


def spark(bins):
    chars = "▁▂▃▄▅▆▇█"
    mx = max(bins) if bins else 0
    out = []
    for v in bins:
        if mx == 0 or v == 0:
            out.append(fg(238, "▁"))
        else:
            i = min(7, int(v / mx * 7.999))
            out.append(fg(46 if i >= 5 else 82 if i >= 3 else 34, chars[i]))
    return "".join(out), mx


# ───────────────────────── кадр ─────────────────────────
def render(m, width, full_table=False, interval=2):
    W = max(64, min(width, 118))
    L = []
    now_s = datetime.fromtimestamp(m["ts"]).strftime("%d.%m.%Y  %H:%M:%S")
    title = bold(fg(51, "◆ PARSER CONTROL")) + dim("  ·  мониторинг аккаунтов и потока комментариев")
    right = dim(f"{now_s}  ·  обновление {interval}с")
    L.append(" " + title + " " * max(1, W - 1 - vlen(title) - vlen(right)) + right)

    working, total = m["working"], m["total_accounts"]
    ratio = working / total if total else 0
    col = 46 if ratio >= 0.9 else 220 if ratio >= 0.7 else 196
    w10 = m["windows"][0]

    left = box("РАБОТАЮТ АККАУНТЫ", [""] + bigtext(f"{working}/{total}", col) + [
        "", fg(col, "█" * round(ratio * 22)) + fg(238, "░" * (22 - round(ratio * 22))) + f"  {ratio * 100:.0f}%", ""],
        W // 2, col)
    rate_col = 46 if w10["per_sec"] >= 1 else 220 if w10["per_sec"] > 0 else 196
    rnum = f"{w10['per_sec']:.2f}"
    rbody = [""] + bigtext(rnum, rate_col) + ["", dim(f"уник. комментариев/с · среднее за {w10['minutes']} мин"), ""]
    right_box = box("УНИКАЛЬНЫХ В СЕКУНДУ", rbody, W - W // 2 - 1, rate_col)
    L += side_by_side(left, right_box)

    # окна
    hdr = f"{'Окно':<8}{'Уникальных':>12}{'Ср./сек':>11}{'Ср./мин':>11}{'Отправок':>11}{'Дубли':>8}"
    rows = [dim(hdr)]
    partial = False
    for w in m["windows"]:
        star = "*" if w["partial"] else " "
        partial |= w["partial"]
        rows.append(
            pad(bold(f"{w['minutes']} мин"), 8)
            + pad(fg(51, num(w["unique"])), 12, "r")
            + pad(bold(fg(46, f"{w['per_sec']:.2f}")), 11, "r")
            + pad(fg(46, f"{w['per_min']:.0f}"), 11, "r")
            + pad(dim(num(w["total_sends"])), 11, "r")
            + pad(dim(f"{w['dup_ratio'] * 100:.0f}%"), 8, "r") + star)
    rows.append("")
    sp, mx = spark(m["per_minute_bins"])
    rows.append(dim("Уникальных в минуту, последние 60 мин:"))
    rows.append(sp + dim(f"  макс {mx}/мин  ·  сейчас {m['last_60s_unique']}/мин"))
    rows.append(dim("-60м" + " " * 49 + "сейчас"))
    if partial:
        rows.append(dim(f"* данных меньше окна — среднее за {fmt_ago(m['span_total_sec'])} работы"))
    L += box("УНИКАЛЬНЫЕ КОММЕНТАРИИ → КОЛЛЕКТОР (дедупликация по всем аккаунтам)", rows, W, 51)

    # опрос / свежесть / дубли
    po = m["polling"]
    w60 = m["windows"][-1]
    dup10 = w10["dup_ratio"] * 100
    dupc = 46 if w60["dup_ratio"] < 0.05 else 220 if w60["dup_ratio"] < 0.3 else 196
    rows = ["Дубли, дошедшие до коллектора: " + bold(fg(dupc, "%.0f%%" % dup10))
            + dim("  (за 10 мин; лишние отсекаются до отправки)")]
    if po["overlap"] is not None:
        ov_txt = "%.0f%%" % (po["overlap"] * 100)
        total_fresh = po["dup_5m"] + po["sent_5m"]
        rows.append("Перекрытие запросов: " + bold(ov_txt)
                    + dim("  — %s из %s свежих твитов за 5 мин уже были у другого аккаунта"
                          % (num(po["dup_5m"]), num(total_fresh))))
    if po["age_p50"] is not None:
        a90 = po["age_p90"] or 0
        ac = 46 if a90 <= 6 else 220 if a90 <= 9 else 196
        old = ""
        if po["old_share"] is not None:
            old = " · старше лимита отброшено %.0f%%" % (po["old_share"] * 100)
        rows.append("Свежесть при захвате: медиана " + bold("%.1f с" % po["age_p50"])
                    + " · p90 " + bold(fg(ac, "%.1f с" % a90)) + dim(old))
    if po["queue"]:
        rows.append("Очередь опроса: " + bold(str(po["queue"])) + " акк. × шаг "
                    + bold("%.2f с" % (po["delta"] or 0))
                    + dim("  ≈ %.2f запросов/с всего  ·  режим %s" % (po["req_per_s"], po["cadence"])))
    else:
        rows.append(dim("Очередь опроса: не активна (старое расписание) · ≈ %.2f запросов/с всего"
                        % po["req_per_s"]))
    L += box("ОПРОС · СВЕЖЕСТЬ · ДУБЛИ", rows, W, 75)

    # воронка: куда уходят твиты
    fu = m["funnel"]
    if not fu["ready"]:
        frows = [dim("Воронка накапливается (нужно ~20 с наблюдений в живом режиме)…")]
    else:
        use = fu["req_rate"] / fu["req_max"] if fu["req_max"] else 0
        usec = 46 if use >= 0.85 else 220 if use >= 0.6 else 196
        eff = fu["sent_rate"] / fu["ceiling"] if fu["ceiling"] else 0
        effc = 46 if eff >= 0.6 else 220 if eff >= 0.3 else 196
        frows = [
            "Запросы: " + bold(fg(usec, "%.2f/с" % fu["req_rate"])) + " из " + bold("%.2f/с" % fu["req_max"])
            + dim(" возможных (%.0f%% лимита, 429: %.0f%%)" % (use * 100, fu["r429_share"] * 100)),
            "Твитов в ответах: " + bold("%.1f/с" % fu["fetched_rate"])
            + dim("  (в среднем %.1f на ответ%s)" % (fu["page_avg"] or 0,
                                                   ", просим %s" % fu["count"] if fu["count"] else "")),
            "  ├ старше %s с — отброшено: %s" % (fu["max_age"] or "?", bold("%.0f%%" % (fu["old"] * 100))),
            "  ├ слишком короткие: " + bold("%.0f%%" % (fu["short"] * 100)),
            "  ├ уже взяты другим аккаунтом: " + bold("%.0f%%" % (fu["dup"] * 100)),
            "  └ ушло в коллектор: " + bold(fg(46, "%.0f%%" % (fu["sent"] * 100)))
            + dim("  = %.2f уникальных/с" % fu["sent_rate"]),
            "Потолок для %d акк. при странице %.0f: %s — сейчас %s от потолка"
            % (fu["alive"], fu["page_avg"] or 20, bold("%.1f/с" % fu["ceiling"]),
               bold(fg(effc, "%.0f%%" % (eff * 100)))),
        ]
        loss = {"old": fu["old"], "short": fu["short"], "dup": fu["dup"]}
        worst = max(loss, key=loss.get)
        tips = []
        if use < 0.6:
            tips = ["→ Главная потеря: аккаунты используют лишь %.0f%% лимита запросов" % (use * 100),
                    "  (паузы 429, мёртвые аккаунты или старое расписание CADENCE=off)."]
        elif worst == "old" and loss["old"] > 0.3:
            tips = ["→ Главная потеря: твиты старше %s с — X отдаёт их в поиске с задержкой." % (fu["max_age"] or "?"),
                    "  Охват вырастет с MAX_TWEET_AGE_SEC побольше, но свежесть упадёт."]
        elif worst == "dup" and loss["dup"] > 0.3:
            tips = ["→ Главная потеря: аккаунты видят одни и те же твиты — поток этого запроса исчерпан.",
                    "  Больше аккаунтов не поможет: нужны РАЗНЫЕ запросы для разных аккаунтов (QUERIES)."]
        elif eff < 0.6:
            tips = ["→ Ответы X «тонкие»: проверь размер страницы (в среднем %.0f) и SEARCH_COUNT." % (fu["page_avg"] or 0)]
        frows += [fg(220, t) for t in tips]
    L += box("ВОРОНКА · КУДА УХОДЯТ ТВИТЫ (последние 5 мин)", frows, W, 208)

    gr = m.get("groups") or {}
    if len(gr) > 1 and fu["ready"]:
        qrows = [dim("%-3s %-5s %10s %8s  %s" % ("#", "акк.", "уник./с", "дубли", "запрос"))]
        for g in sorted(gr):
            x = gr[g]
            qrows.append("%-3s %-5s %10s %8s  %s" % (
                g + 1, x["accounts"], bold(fg(46, "%.2f" % x["sent_rate"])),
                "%.0f%%" % (x["dup_share"] * 100), dim(x["query"][:max(20, W - 40)])))
        qrows.append(dim("Сумма уникальных/с по запросам: %.2f. Если она выше, чем с одним запросом, потоки действительно разные."
                         % sum(x["sent_rate"] for x in gr.values())))
        L += box("ЗАПРОСЫ · вклад каждой группы аккаунтов", qrows, W, 177)

    # состояние аккаунтов
    cnt = m["counts"]
    order = ["ok", "throttled", "starting", "empty", "auth", "error", "offline", "stopped", "missing"]
    legend = "  ".join(f"{dot(s)} {STATE[s][2]} {bold(str(cnt[s]))}" for s in order if cnt.get(s))
    body = [legend or dim("нет данных"), ""]
    accs = m["accounts"]
    if not full_table:
        per_row = max(4, (W - 4) // 5)
        cells = [f"{dim(f'{i:02d}')}{dot(a['state'])}" for i, a in accs.items()]
        for i in range(0, len(cells), per_row):
            body.append("  ".join(cells[i:i + per_row]))
        bad = [(i, a) for i, a in accs.items() if a["state"] not in ("ok", "throttled", "starting")]
        if bad:
            body += ["", bold(fg(196, f"Требуют внимания: {len(bad)}"))]
            for i, a in bad[:8]:
                last = f"твиты {fmt_ago(a['last_tweets_ago'])} назад" if a.get("last_tweets_ago") else "твитов не было"
                body.append(f"{dim('#')}{i:<3}{dot(a['state'])} {STATE.get(a['state'], ('', 0, a['state']))[2]:<16}"
                            f"{dim(a.get('reason') or '')}  {dim(last)}")
            if len(bad) > 8:
                body.append(dim(f"… и ещё {len(bad) - 8} (нажми f — полная таблица)"))
    else:
        body.append(dim(f"{'#':>3}  {'Статус':<16}{'Стр.':<5}{'Режим':<12}{'Пульс':>6}{'Твиты':>8}{'Отпр/10м':>10}{'Инт.':>7}{'429':>6}{'Ошиб.':>7}  Причина"))
        for i, a in accs.items():
            if a["state"] == "missing":
                body.append(f"{i:>3}  {dot('missing')} {'нет данных':<14}")
                continue
            mode = f"Chrome {a['chrome']}" if a.get("chrome") else a.get("mode", "?")
            lt = fmt_ago(a["last_tweets_ago"]) if a.get("last_tweets_ago") is not None else "—"
            body.append(f"{i:>3}  {dot(a['state'])} {STATE.get(a['state'], ('', 0, a['state']))[2]:<14}"
                        f"{a['cc']:<5}{mode:<12}{fmt_ago(a['age']):>6}{lt:>8}{a['sends10']:>10}"
                        f"{(format(a['interval'], '.0f') + 'с') if a.get('interval') else '—':>7}"
                        f"{a['r429']:>6}{a['errors']:>7}  {dim(a.get('reason') or '')}")
    L += box("АККАУНТЫ", body, W, 141)

    # коллектор
    co = m["collector"]
    tot = co["ok_5m"] + co["fail_5m"]
    if tot == 0 and not co.get("warm"):
        cs = dim("отправка в коллектор: статистика накапливается…")
    elif tot == 0:
        cs = fg(220, "⚠ за 5 мин ни одного ответа от коллектора")
    elif co["ok_5m"] == 0:
        cs = bold(fg(196, f"✗ коллектор не принимает: {co['fail_5m']} ошибок за 5 мин"))
    elif co["fail_5m"] / tot > 0.05:
        cs = fg(220, f"⚠ ошибок отправки {co['fail_5m'] / tot * 100:.0f}% ({co['fail_5m']} из {tot}) за 5 мин")
    else:
        cs = fg(46, f"✓ коллектор принимает · ошибок {co['fail_5m']} из {tot} за 5 мин")
    L.append(" " + cs + "   " + dim("[q] выход  [f] таблица  [r] обновить"))
    return L


# ───────────────────────── запуск ─────────────────────────
def run_live(store, interval):
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd) if sys.stdin.isatty() else None
    out = sys.stdout

    def restore():
        if old is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()

    atexit.register(restore)
    out.write("\x1b[?1049h\x1b[?25l")
    if old is not None:
        tty.setcbreak(fd)
    full = False
    try:
        while True:
            now = time.time()
            store.refresh(now)
            size = shutil.get_terminal_size((100, 40))
            lines = render(store.metrics(now), size.columns, full, interval)
            lines = lines[:max(5, size.lines - 1)]
            out.write("\x1b[H" + "".join(l + "\x1b[K\n" for l in lines) + "\x1b[J")
            out.flush()
            if old is None:
                time.sleep(interval)
                continue
            r, _, _ = select.select([sys.stdin], [], [], interval)
            if r:
                ch = sys.stdin.read(1).lower()
                if ch in ("q", "\x03"):
                    break
                if ch == "f":
                    full = not full
    except KeyboardInterrupt:
        pass
    finally:
        restore()
        atexit.unregister(restore)


def main():
    global USE_COLOR
    ap = argparse.ArgumentParser(description="Панель парсеров")
    ap.add_argument("--status", default="status", help="папка статуса (по умолчанию ./status)")
    ap.add_argument("--compose", default="docker-compose.yml")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--once", action="store_true", help="один кадр и выход")
    ap.add_argument("--json", action="store_true", help="вывести метрики в JSON")
    ap.add_argument("--plain", action="store_true", help="без цветов")
    ap.add_argument("--table", action="store_true", help="сразу полная таблица аккаунтов")
    ap.add_argument("--brief", action="store_true", help="одна строка с главными цифрами (для сравнения режимов)")
    ap.add_argument("--sample", type=float, default=20.0,
                    help="для --once/--json/--brief: сколько секунд наблюдать для воронки (0 — не ждать)")
    a = ap.parse_args()

    if a.plain or os.environ.get("NO_COLOR") or (not sys.stdout.isatty() and not a.once):
        USE_COLOR = False
    status = Path(a.status)
    if not status.is_dir():
        print(f"Папка {status} не найдена. Запусти парсеры (docker compose up -d) — они создадут её сами.", file=sys.stderr)
        sys.exit(1)
    store = Store(status, Path(a.compose))
    if a.json or a.once or a.brief:
        now = time.time()
        store.refresh(now)
        if a.sample > 0:
            time.sleep(a.sample)
            now = time.time()
            store.refresh(now)
        m = store.metrics(now)
        if a.brief:
            w, f = m["windows"][0], m["funnel"]
            reqs = ("%.2f из %.2f/с" % (f["req_rate"], f["req_max"])) if f["ready"] else "мало данных"
            print("работают %d/%d | уникальных/с (10м): %.2f | дубли в коллектор: %.0f%% | запросы: %s"
                  % (m["working"], m["total_accounts"], w["per_sec"], w["dup_ratio"] * 100, reqs)
                  + (" | воронка: старше %.0f%%, короткие %.0f%%, чужие дубли %.0f%%, ушло %.0f%%, страница %.1f"
                     % (f["old"] * 100, f["short"] * 100, f["dup"] * 100, f["sent"] * 100, f["page_avg"] or 0)
                     if f["ready"] else " | воронка: мало данных"))
        elif a.json:
            print(json.dumps(m, ensure_ascii=False, indent=2, default=str))
        else:
            width = shutil.get_terminal_size((110, 40)).columns
            print("\n".join(render(m, width, a.table, a.interval)))
        return
    run_live(store, a.interval)


if __name__ == "__main__":
    main()
