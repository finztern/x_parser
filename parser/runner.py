#!/usr/bin/env python3
"""
runner.py — все парсеры в ОДНОМ контейнере.

Для каждого аккаунта запускает свой процесс `main.py` (PARSER_INDEX, куки, нода, запрос — свои), следит за ним и
перезапускает с паузой при падении. Дедупликация и статусы для панели работают как раньше — через общую папку status.

Настройка (переменные окружения):
  ACCOUNTS       какие аккаунты:  auto (по умолчанию — все cookies/cookies_N.json) | 1-41 | 1,3,5-7
  QUERY_RANGES   запросы по группам:  «1-14=запрос A;15-28=запрос B;29-41=запрос C» (остальным — MAIN_QUERY)
  BINDINGS_FILE  привязка к нодам, строки «N = селектор» (по умолчанию /app/bindings.conf, необязательный)
  VLESS_FILE     старый vless.conf (/app/vless.conf): если для аккаунта нет привязки, берём ноду из его vless-ссылки
  Селектор ноды: #12 | port:20011 | ip:1.2.3.4 | key:<ключ> | уникальный кусок тега (см. ./hubctl.sh nodes)
  Порядок выбора ноды для аккаунта N: bindings.conf → переменная NODE_N → vless.conf.
  START_SPREAD_SEC  пауза между запусками процессов (по умолчанию 2 с)

Команды без перезапуска контейнера (файлы в status/runner_cmd/, их кладёт login.sh после логина):
  restart_N   перезапустить процесс аккаунта N сразу (или запустить, если его ещё нет — например, новые куки)
"""
import asyncio
import glob
import hashlib
import os
import re
import signal
import sys
import time
from urllib.parse import urlparse

HERE         = os.path.dirname(os.path.abspath(__file__))
COOKIES_DIR  = os.getenv("COOKIES_DIR", "/app/cookies")
BINDINGS     = os.getenv("BINDINGS_FILE", "/app/bindings.conf")
VLESS_FILE   = os.getenv("VLESS_FILE", "/app/vless.conf")
SPREAD       = float(os.getenv("START_SPREAD_SEC", "2"))
RESTART_BASE = float(os.getenv("RESTART_BASE_SEC", "20"))
RESTART_MAX  = float(os.getenv("RESTART_MAX_SEC", "300"))
BAD_BINDING_WAIT = float(os.getenv("BAD_BINDING_WAIT_SEC", "600"))
CMD_DIR      = os.path.join(os.getenv("STATUS_DIR", "/app/status"), "runner_cmd")
POLL_SEC     = float(os.getenv("RUNNER_POLL_SEC", "5"))
CHILD_CMD    = os.getenv("RUNNER_CMD", "").split() or [sys.executable, "-u", os.path.join(HERE, "main.py")]


def log(msg: str):
    print(f"[runner] {msg}", flush=True)


# ── разбор настроек ───────────────────────────────────────────────────────
def parse_numbers(spec: str) -> list:
    """'1-3,7' → [1,2,3,7]"""
    out = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValueError(f"не понял «{part}» в списке аккаунтов")
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        out += range(lo, hi + 1)
    return sorted(set(out))


def discover_accounts(spec: str, cookies_dir: str = COOKIES_DIR) -> list:
    spec = (spec or "auto").strip().lower()
    if spec == "auto":
        found = []
        for p in glob.glob(os.path.join(cookies_dir, "cookies_*.json")):
            m = re.fullmatch(r"cookies_(\d+)\.json", os.path.basename(p))
            if m:
                found.append(int(m.group(1)))
        return sorted(found)
    return parse_numbers(spec)


def parse_query_ranges(spec: str) -> list:
    """'1-14=запрос A;15-28=запрос B' → [(1,14,'запрос A'), (15,28,'запрос B')]"""
    out = []
    for chunk in (spec or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        rng, _, query = chunk.partition("=")
        nums = parse_numbers(rng)
        if not nums or not query.strip():
            raise ValueError(f"QUERY_RANGES: не понял «{chunk}»")
        out.append((nums[0], nums[-1], query.strip()))
    return out


def query_for(n: int, ranges: list, default: str) -> str:
    for lo, hi, q in ranges:
        if lo <= n <= hi:
            return q
    return default


def read_kv(path: str) -> dict:
    """Строки «N = значение» / «account_N = значение»; # — комментарий. → {N: значение}"""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                v = re.split(r"\s#\s", v, maxsplit=1)[0]          # «N = key:abc  # комментарий»
                m = re.fullmatch(r"(?:account_)?(\d+)", k.strip())
                if m and v.strip():
                    out[int(m.group(1))] = v.strip()
    except OSError:
        pass
    return out


def vless_key(url: str) -> str:
    """Ключ ноды для vless-ссылки. ДОЛЖЕН совпадать с hub/subparse.node_key (проверяется тестом)."""
    u = urlparse(url)
    raw = f"vless|{u.hostname}|{u.port or 443}|{u.username}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def _norm(sel: str) -> str:
    """Ссылку vless:// вместо селектора превращаем в key:… (можно вставлять ссылку прямо в bindings.conf)."""
    return f"key:{vless_key(sel)}" if sel.startswith("vless://") else sel


def selector_for(n: int, bindings: dict, vless: dict):
    if n in bindings:
        return _norm(bindings[n]), "bindings.conf"
    env = os.getenv(f"NODE_{n}", "").strip()
    if env:
        return _norm(env), f"NODE_{n}"
    url = vless.get(n, "")
    if url.startswith("vless://"):
        return f"key:{vless_key(url)}", "vless.conf"
    return None, ""


# ── супервизор ────────────────────────────────────────────────────────────
children = {}   # n → Process
tasks    = {}   # n → asyncio.Task
wake     = {}   # n → Event: «не жди паузу, перезапусти сейчас»
CFG      = {}   # настройки, прочитанные при старте


def make_env(n: int):
    """Окружение процесса аккаунта N. → (env | None, причина). Файлы привязок читаем заново — правки подхватываются."""
    cookies = os.path.join(COOKIES_DIR, f"cookies_{n}.json")
    if not os.path.isfile(cookies):
        return None, f"нет {cookies}"
    sel, src = selector_for(n, read_kv(BINDINGS), read_kv(VLESS_FILE))
    if not sel and os.getenv("VPN_HUB_API", "") and not os.getenv("ALLOW_NO_NODE"):
        return None, f"нет привязки к ноде (bindings.conf / NODE_{n} / vless.conf)"
    env = dict(os.environ, PARSER_INDEX=str(n), COOKIES_FILE=cookies, TOTAL_PARSERS=CFG["total"],
               MAIN_QUERY=query_for(n, CFG["ranges"], CFG["default_q"]))
    if sel:
        env["NODE"] = sel
    else:
        env.pop("NODE", None)
    return env, src


async def pump(n: int, proc):
    tag = f"[p{n}]"
    while True:
        raw = await proc.stdout.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip()
        if line:
            print(line if tag in line else f"{tag} {line}", flush=True)


async def sleep_or_wake(n: int, seconds: float):
    ev = wake[n]
    try:
        await asyncio.wait_for(ev.wait(), seconds)
    except asyncio.TimeoutError:
        pass
    ev.clear()


async def run_account(n: int, delay: float):
    wake[n] = asyncio.Event()
    await sleep_or_wake(n, delay)
    backoff = RESTART_BASE
    while True:
        env, info = make_env(n)
        if env is None:
            log(f"⚠️ p{n}: пропуск — {info}; проверю через {BAD_BINDING_WAIT:.0f} с")
            await sleep_or_wake(n, BAD_BINDING_WAIT)
            continue
        started = time.time()
        proc = await asyncio.create_subprocess_exec(
            *CHILD_CMD, env=env, cwd=HERE, limit=1 << 20,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        children[n] = proc
        log(f"p{n}: запущен (pid {proc.pid}, нода {env.get('NODE', '—')})")
        await pump(n, proc)
        rc = await proc.wait()
        children.pop(n, None)
        if wake[n].is_set():                            # перезапуск по команде — без паузы
            wake[n].clear()
            log(f"p{n}: перезапуск по команде")
            backoff = RESTART_BASE
            continue
        if time.time() - started > 600:
            backoff = RESTART_BASE                      # работал долго — сбрасываем нарастающую паузу
        wait = BAD_BINDING_WAIT if rc == 2 else backoff
        log(f"p{n}: завершился с кодом {rc}, перезапуск через {wait:.0f} с")
        await sleep_or_wake(n, wait)
        if rc != 2:
            backoff = min(backoff * 2, RESTART_MAX)


async def watch_commands():
    """status/runner_cmd/restart_N → перезапустить (или запустить) аккаунт N."""
    while True:
        await asyncio.sleep(POLL_SEC)
        try:
            names = os.listdir(CMD_DIR)
        except OSError:
            continue
        for name in names:
            m = re.fullmatch(r"restart_(\d+)", name)
            if not m:
                continue
            n = int(m.group(1))
            try:
                os.remove(os.path.join(CMD_DIR, name))
            except OSError:
                pass
            t = tasks.get(n)
            if t is None or t.done():
                log(f"команда: запуск p{n}")
                tasks[n] = asyncio.create_task(run_account(n, 0))
            else:
                log(f"команда: перезапуск p{n}")
                wake[n].set()
                proc = children.get(n)
                if proc is not None and proc.returncode is None:
                    proc.terminate()


async def stop_all():
    for proc in list(children.values()):
        if proc.returncode is None:
            proc.terminate()
    for proc in list(children.values()):
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            proc.kill()


async def amain():
    accounts = discover_accounts(os.getenv("ACCOUNTS", "auto"))
    if not accounts:
        log(f"❌ нет аккаунтов: в {COOKIES_DIR} нет cookies_N.json (или пустой ACCOUNTS)")
        sys.exit(1)
    CFG.update(ranges=parse_query_ranges(os.getenv("QUERY_RANGES", "")),
               default_q=os.getenv("MAIN_QUERY", "filter:replies lang:en"),
               total=os.getenv("TOTAL_PARSERS") or str(max(accounts)))

    runnable = []
    for n in accounts:
        env, info = make_env(n)
        if env is None:
            log(f"⚠️ пропущен p{n}: {info}")
        else:
            runnable.append(n)
    if not runnable:
        log("❌ нечего запускать")
        sys.exit(1)
    log(f"аккаунтов к запуску: {len(runnable)} из {len(accounts)}, TOTAL_PARSERS={CFG['total']}")

    loop = asyncio.get_running_loop()
    for i, n in enumerate(runnable):
        tasks[n] = asyncio.create_task(run_account(n, i * SPREAD))
    watcher = asyncio.create_task(watch_commands())
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log("остановка…")
    watcher.cancel()
    for t in tasks.values():
        t.cancel()
    await stop_all()


if __name__ == "__main__":
    asyncio.run(amain())
