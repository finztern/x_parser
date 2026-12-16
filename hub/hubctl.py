#!/usr/bin/env python3
"""hubctl.py — управление хабом изнутри контейнера (см. ../hubctl.sh).

  hubctl.py nodes [фильтр]      список нод: #, порт, тип, сервер, тег
  hubctl.py resolve <q>         какая нода подходит под запрос (порт / #N / ip:… / тег)
  hubctl.py check <q|all>       задержка до https://x.com через ноду (all — все)
  hubctl.py exit <q>            реальный выходной IP и страна ноды
  hubctl.py bindline <N> <q>    строка для bindings.conf («N = key:… # тег») — стабильная привязка аккаунта N к ноде
"""
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "http://127.0.0.1:9099"


def get(path: str, **params):
    url = f"{API}{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    try:
        return json.load(urllib.request.urlopen(url, timeout=60))
    except urllib.error.HTTPError as e:
        return json.load(e)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    cmd, arg = sys.argv[1], " ".join(sys.argv[2:])
    if cmd == "nodes":
        for n in get("/nodes", q=arg):
            print(f"#{n['idx']:<4} :{n['port']}  {n['type']:<9} {n['server']}:{n['sport']}  {n['name']}")
    elif cmd == "resolve":
        print(json.dumps(get("/resolve", q=arg), ensure_ascii=False, indent=1))
    elif cmd == "bindline":
        n, _, q = arg.partition(" ")
        r = get("/resolve", q=q.strip())
        if not n.isdigit() or "key" not in r:
            print("❌ " + r.get("error", "нужны номер аккаунта и нода: bindline 2 '#5'"), file=sys.stderr)
            for m in r.get("matches", []):
                print("   " + m, file=sys.stderr)
            sys.exit(1)
        print(f"{n} = key:{r['key']}  # {r['name']} ({r['server']}:{r['sport']}, порт {r['port']})")
    elif cmd == "exit":
        print(json.dumps(get("/exit", q=arg), ensure_ascii=False, indent=1))
    elif cmd == "check":
        if arg == "all":
            res = [get("/check", q=f"port:{n['port']}") for n in get("/nodes")]
            ok = [r for r in res if r.get("ok")]
            for r in res:
                print(f"{'ok ' if r.get('ok') else 'FAIL'} :{r['port']} {r.get('ms','')}ms {r['name']}")
            print(f"\nрабочих {len(ok)} из {len(res)}")
        else:
            print(json.dumps(get("/check", q=arg), ensure_ascii=False, indent=1))
    else:
        print(f"❌ неизвестная команда «{cmd}»\n{__doc__}", file=sys.stderr)
        sys.exit(2)


main()
