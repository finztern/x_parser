#!/usr/bin/env bash
# Отчёт о размере проекта и безопасная очистка.
#   ./cleanup.sh               — только ОТЧЁТ: что сколько весит и сколько можно освободить (ничего не удаляет)
#   ./cleanup.sh --clean       — удалить кэши профилей Chrome, старые служебные файлы, __pycache__, лишние бэкапы
#   ./cleanup.sh --clean --docker  — + почистить кэш сборки Docker и неиспользуемые образы (контейнеры и тома не трогает)
#   ./cleanup.sh --deep --yes  — УДАЛИТЬ профили Chrome целиком (сессии браузера; куки для парсеров и отпечатки остаются,
#                               но для нового логина придётся вводить пароль заново)
# Куки (cookies/), отпечатки (profiles/N/fingerprint.json), vless.conf и .env никогда не удаляются.
set -euo pipefail
cd "$(dirname "$0")"
command -v python3 >/dev/null 2>&1 || { echo "❌ нужен python3: sudo apt install -y python3" >&2; exit 1; }
exec python3 - "$@" <<'PYEOF'
import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(".").resolve()
COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def col(n, s):
    return "\x1b[38;5;%dm%s\x1b[0m" % (n, s) if COLOR else str(s)


def hum(n):
    n = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or unit == "ТБ":
            return ("%.0f %s" % (n, unit)) if unit == "Б" else ("%.1f %s" % (n, unit))
        n /= 1024


def size(path: Path) -> int:
    """Размер файла или каталога (симлинки не разыменовываем)."""
    try:
        if path.is_symlink() or path.is_file():
            return path.lstat().st_size
        total = 0
        for dp, dn, fn in os.walk(path, onerror=lambda e: None):
            for f in fn:
                try:
                    total += os.lstat(os.path.join(dp, f)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


# Каталоги внутри профиля Chrome, которые Chrome создаёт заново сам (кэши, скачанные модели/компоненты).
# Cookies, Local Storage, Preferences, Login Data и т.п. сюда НЕ входят.
CACHE_PATHS = [
    "Default/Cache", "Default/Code Cache", "Default/GPUCache", "Default/DawnGraphiteCache", "Default/DawnWebGPUCache",
    "Default/Media Cache", "Default/Service Worker/CacheStorage", "Default/Service Worker/ScriptCache",
    "GrShaderCache", "ShaderCache", "GraphiteDawnCache", "component_crx_cache", "extensions_crx_cache",
    "OptGuideOnDeviceModel", "optimization_guide_model_store", "BrowserMetrics", "Crashpad", "Safe Browsing",
    "segmentation_platform", "Subresource Filter", "WidevineCdm", "screen_ai", "ZxcvbnData", "OnDeviceHeadSuggestModel",
]


def profile_dirs():
    base = ROOT / "profiles"
    return sorted(p for p in base.glob("*/chrome") if p.is_dir()) if base.is_dir() else []


def old_status_items():
    """Служебные файлы статуса, которые парсеры сами не успели убрать (остановлены давно)."""
    items, now = [], time.time()
    claims = ROOT / "status" / "claims"
    if claims.is_dir():
        limit = int(now // 60) - 15
        items += [d for d in claims.iterdir() if d.name.isdigit() and int(d.name) < limit]
    sent = ROOT / "status" / "sent"
    if sent.is_dir():
        for d in sent.iterdir():
            if d.is_dir():
                items += [f for f in d.iterdir() if f.name.isdigit() and int(f.name) < now - 7200]
    st = ROOT / "status"
    if st.is_dir():
        items += list(st.glob(".*.tmp"))
    return items


def extra_items():
    items = [p for p in ROOT.rglob("__pycache__") if "profiles" not in p.relative_to(ROOT).parts]
    items += sorted(ROOT.glob("vless.conf.bak-*"))[:-3]          # оставляем 3 последних бэкапа
    return items


def run_ok(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None


def login_running():
    r = run_ok(["docker", "ps", "-q", "--filter", "name=twitter-login"]) if shutil.which("docker") else None
    return bool(r and r.stdout.strip())


def remove(path: Path, errors: list):
    def onerr(func, p, exc):
        errors.append(str(p))
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, onerror=onerr)
        else:
            path.unlink()
    except OSError:
        errors.append(str(path))


def confirm(prompt) -> bool:
    """Вопрос через /dev/tty (stdin занят самим скриптом). Без терминала — отказ: нужен --yes."""
    try:
        fd = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        print("нет терминала для подтверждения — добавь --yes")
        return False
    try:
        os.write(fd, prompt.encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            ch = os.read(fd, 1)
            if not ch:
                break
            data += ch
    finally:
        os.close(fd)
    return data.decode("utf-8", "replace").strip().lower() == "yes"


def main():
    ap = argparse.ArgumentParser(description="Отчёт и очистка")
    ap.add_argument("--clean", action="store_true", help="выполнить безопасную очистку")
    ap.add_argument("--deep", action="store_true", help="удалить профили Chrome целиком")
    ap.add_argument("--docker", action="store_true", help="+ очистка кэша сборки и неиспользуемых образов Docker")
    ap.add_argument("--yes", action="store_true", help="не спрашивать подтверждение для --deep")
    a = ap.parse_args()

    total0 = size(ROOT)
    print(col(51, "Проект: %s — %s" % (ROOT, hum(total0))))
    print()
    print(col(244, "Размер по папкам верхнего уровня:"))
    tops = sorted(((size(p), p.name) for p in ROOT.iterdir()), reverse=True)
    for sz, name in tops[:10]:
        bar = "█" * int(30 * sz / max(1, tops[0][0]))
        print("  %-22s %10s  %s" % (name, hum(sz), col(75, bar)))

    profs = profile_dirs()
    cache_total = 0
    if profs:
        print()
        print(col(244, "Профили Chrome (%d шт.): всего / из них кэши, которые Chrome создаст заново:" % len(profs)))
        rows = []
        for chrome in profs:
            c = sum(size(chrome / rel) for rel in CACHE_PATHS)
            cache_total += c
            rows.append((size(chrome), c, chrome.parent.name))
        rows.sort(reverse=True)
        for tot, c, name in rows[:8]:
            print("  аккаунт %-4s %10s / %10s" % (name, hum(tot), hum(c)))
        if len(rows) > 8:
            print("  … и ещё %d профилей" % (len(rows) - 8))
        print("  итого кэшей: %s из %s" % (col(220, hum(cache_total)), hum(sum(r[0] for r in rows))))

    junk = old_status_items() + extra_items()
    junk_size = sum(size(p) for p in junk)
    print()
    print(col(244, "Прочий мусор (старые файлы статуса, __pycache__, лишние бэкапы vless.conf): ") + hum(junk_size))

    if shutil.which("docker"):
        r = run_ok(["docker", "system", "df"])
        if r and r.returncode == 0:
            print()
            print(col(244, "Docker (хранится вне папки проекта, в /var/lib/docker):"))
            print("  " + "\n  ".join(r.stdout.strip().splitlines()))

    print()
    print("Можно освободить безопасно: %s" % col(46, hum(cache_total + junk_size)))

    if not (a.clean or a.deep):
        print(col(244, "(это отчёт; для очистки: ./cleanup.sh --clean)"))
        return 0

    if login_running():
        print(col(196, "❌ сейчас идёт логин аккаунта (контейнер twitter-login) — профиль Chrome занят. Дождись конца и повтори."))
        return 1

    errors = []
    if a.deep:
        if not a.yes and not confirm(col(196, "Удалить профили Chrome целиком (%d шт.)? "
                                              "Для нового логина понадобится пароль. Введи yes: " % len(profs))):
            print("отменено")
            return 1
        for chrome in profs:
            remove(chrome, errors)
    else:
        for chrome in profs:
            for rel in CACHE_PATHS:
                p = chrome / rel
                if p.exists():
                    remove(p, errors)
    for p in junk:
        if p.exists():
            remove(p, errors)

    if a.docker and shutil.which("docker"):
        print(col(244, "Docker: чищу кэш сборки и неиспользуемые образы…"))
        for cmd in (["docker", "builder", "prune", "-f"], ["docker", "image", "prune", "-f"]):
            r = run_ok(cmd)
            if r:
                print("  %s → %s" % (" ".join(cmd[1:3]), (r.stdout.strip().splitlines() or [""])[-1]))

    total1 = size(ROOT)
    print()
    print(col(46, "Готово: было %s, стало %s, освобождено %s" % (hum(total0), hum(total1), hum(max(0, total0 - total1)))))
    if errors:
        print(col(220, "⚠ не удалось удалить %d путей (вероятно, файлы принадлежат root): "
                       "sudo chown -R $USER:$USER profiles status  и повтори" % len(errors)))
        for e in errors[:3]:
            print("   ", e)
    return 0


sys.exit(main())
PYEOF
