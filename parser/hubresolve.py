"""
hubresolve.py — привязка парсера к ноде хаба (vpnhub).

Если заданы NODE и VPN_HUB_API, спрашиваем у хаба порт нужной ноды и выставляем HTTP_PROXY/HTTPS_PROXY
ДО того, как main.py и client.py прочитают их при импорте. Без NODE ничего не делает (старый режим:
прокси 127.0.0.1:7890 внутри сетевого пространства vpn-контейнера).
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _say(msg: str):
    print(f"[hub] {msg}", file=sys.stderr, flush=True)


def apply():
    node = os.getenv("NODE", "").strip()
    api = os.getenv("VPN_HUB_API", "http://vpnhub:9099").rstrip("/")
    if not node:
        return
    url = f"{api}/resolve?" + urllib.parse.urlencode({"q": node})
    deadline = time.time() + 120
    while True:
        try:
            n = json.load(urllib.request.urlopen(url, timeout=10))
            break
        except urllib.error.HTTPError as e:           # хаб ответил: нода не найдена / неоднозначно — ждать бессмысленно
            body = json.load(e)
            _say(f"❌ NODE={node!r}: {body.get('error', e)} " + "; ".join(body.get("matches", [])[:5])
                 + " — привяжи точно: ./hubctl.sh bind <N> '#номер'")
            sys.exit(2)
        except Exception as e:                        # хаб ещё стартует
            if time.time() > deadline:
                _say(f"❌ хаб {api} не отвечает: {e}")
                sys.exit(2)
            time.sleep(3)
    proxy = f"http://{urllib.parse.urlparse(api).hostname}:{n['port']}"
    os.environ["HTTP_PROXY"] = os.environ["HTTPS_PROXY"] = proxy
    _say(f"NODE={node!r} → #{n['idx']} :{n['port']} {n['name']} ({n['type']}, {n['server']}) → {proxy}")
