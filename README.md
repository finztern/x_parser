# GQL Parser — прямые GraphQL-запросы к X (Twitter)

Сбор реплаев X через GraphQL (SearchByRawQuery) с нескольких аккаунтов. Каждый аккаунт работает через **свою** VPN-ноду
(VLESS, mihomo) и отправляет найденные комментарии POST-ом в коллектор (`TARGET_URL`).

```
vless.conf ──► vpn_N (mihomo) ◄── network_mode ── parser_N ──► X (SearchByRawQuery)
                                                       │
                                  замок-дедупликация ──┤──► коллектор (TARGET_URL)
                                  ./status (панель) ◄──┘
```

## Структура

```
twitter_analisys/
├── docker-compose.yml        ← 41 пара сервисов vpn_N + parser_N, общие настройки в x-parser-env
├── .env.example              ← шаблон настроек (копия → .env)
├── vless.conf.example        ← шаблон ссылок нод (копия → vless.conf)
├── cookies/                  ← cookies_N.json (+ meta_N.json — отпечаток браузера) — создаёт login.sh
├── profiles/                 ← профили Chrome и fingerprint.json аккаунтов — создаёт login.sh
├── status/                   ← статус парсеров, замки дедупликации (для панели) — создают парсеры
├── vpn/                      ← образ VPN-контейнера (mihomo + gen_config.py)
├── parser/
│   ├── main.py               ← точка входа: цикл опроса, фильтры, отправка
│   ├── extractors.py         ← разбор GraphQL-ответов, дописывание ссылок
│   ├── endpoints.py          ← URL, queryId, features
│   ├── cadence.py            ← общая очередь опроса аккаунтов
│   ├── dedup.py              ← общий «замок» на твит между аккаунтами
│   ├── fpmeta.py             ← отпечаток аккаунта (UA, sec-ch-ua, языки, TLS-профиль)
│   ├── telemetry.py          ← статус для панели
│   └── rate_limiter.py, humanizer.py, transaction_id.py, client.py, workers.py …
├── login/                    ← ручной логин аккаунта через noVNC (Chrome в контейнере)
├── dashboard/                ← панель (чистый Python)
└── login.sh, dashboard.sh, check_nodes.sh, diag_net.sh, update_nodes.sh, cleanup.sh
```

`cookies/`, `profiles/`, `status/`, `vless.conf` и `.env` — живые данные и секреты: в архив/git они **не входят**
(см. `.gitignore`). Папка `data/` текущим compose не используется.

## Быстрый старт (сервер с Docker)

```bash
cp .env.example .env              # указать TARGET_URL (адрес коллектора, доступный с сервера)
cp vless.conf.example vless.conf  # вписать vless-ссылки: account_N = vless://…#тег
mkdir -p status
chmod +x *.sh

./check_nodes.sh                  # убедиться, что ноды живые
./login.sh 1 --start              # залогинить аккаунт 1 и запустить parser_1 (см. ниже)
docker compose up -d --build      # или поднять все сразу (парсеры без кук завершатся с ошибкой)
./dashboard.sh                    # панель: работающие аккаунты, уникальные комментарии/с
```

## Инструменты

| Скрипт | Что делает |
|---|---|
| `./login.sh N [--start] [--scroll auto\|manual\|none] [--fresh]` | Открывает Chrome аккаунта N в контейнере (нода и локаль/язык/часовой пояс страны ноды), ты логинишься через noVNC, скрипт скроллит ленту и сохраняет `cookies/cookies_N.json` + `meta_N.json`. noVNC слушает только `localhost`: на сервере нужен SSH-туннель (подсказка печатается). Для локальной сети: `BIND_ADDR=0.0.0.0 ./login.sh N` |
| `./dashboard.sh [--once\|--json\|--brief]` | Живая панель: сколько аккаунтов работает, уникальные комментарии/с за 10/30/60 мин (дедупликация по всем аккаунтам), воронка потерь, свежесть, вклад групп запросов. `q` — выход, `f` — таблица аккаунтов |
| `./check_nodes.sh [--no-e2e] [--only …] [--up]` | Проверка нод: порт → TLS → реальный трафик через mihomo → x.com. `--up` поднимает только рабочие |
| `./diag_net.sh [account_N]` | Если контейнер не достаёт до ноды: проверяет один адрес с хоста, из контейнера и из `network=host`, MTU, ufw |
| `./update_nodes.sh [--dry-run]` | Подтягивает свежие ссылки из подписки (`SUBSCRIPTION_URL` в `.env`) и подставляет в `vless.conf` **по тегу после `#`** — аккаунт остаётся на своей ноде. Перезапускает только изменившиеся ноды и их парсеры. Для cron: `*/30 * * * * cd /path && ./update_nodes.sh --quiet >> logs/update_nodes.log 2>&1` |
| `./cleanup.sh [--clean] [--docker]` | Отчёт о размере и безопасная очистка (кэши профилей Chrome, старый статус, бэкапы). Куки и отпечатки не удаляет |

## Настройки

Задаются в `.env` (подхватываются compose) и применяются командой `docker compose up -d`.

| Переменная | Описание | По умолчанию |
|---|---|---|
| `TARGET_URL` | Адрес коллектора (`POST …/store_item`, напрямую, мимо VPN-прокси) | `http://192.168.0.101:9000/store_item` |
| `DEDUP` | Не отправлять твиты, которые уже взял другой аккаунт | `1` |
| `CADENCE` | `grid` — аккаунты опрашивают X по очереди с равным шагом; `auto` — то же + экономия запросов при слабом потоке; `off` — каждый по своему таймеру | `grid` |
| `QUERIES` | Разные поисковые запросы для разных аккаунтов: `'запрос A\|\|запрос B'`; парсер N берёт запрос `(N-1) % число`. Имеет приоритет над `MAIN_QUERY` | пусто |
| `SEARCH_COUNT` | Сколько твитов просить у X за запрос (>20 — эксперимент) | `20` |
| `FP_MODE` | `auto` — запросы с отпечатком из `cookies/meta_N.json` (UA, sec-ch-ua, языки, TLS-профиль Chrome через curl_cffi); `legacy` — httpx и Chrome/120 | `auto` |
| `APPEND_LINKS` | Дописывать в `content` все ссылки твита, которых нет в тексте (` --https://…`: внешние статьи, медиа, видео, превью, цитата) | `1` |
| `SEND_COLLECTED_AT` | Отправлять `collected_at` в UTC | `1` |
| `QUERY_SEARCH_TIMELINE` | queryId SearchByRawQuery (обновлять при «400 Bad Request») | `QpEaoQd4jrW8rPdMhYNQgA` |
| `LOG_LEVEL` | Уровень логов | `INFO` |

Параметры, заданные прямо в `docker-compose.yml` (`x-parser-env` и блоки сервисов): `MAX_TWEET_AGE_SEC=10` (макс. возраст
твита, сек), `CURSOR_PAGES=0` (доп. страниц на раунд), `TOTAL_PARSERS=41` (число парсеров — для сдвига старта и очереди),
`MAIN_QUERY` (в каждом `parser_N`). Остальные настройки читаются из окружения кодом и **не передаются** compose,
пока их не добавить в `x-parser-env`: `MIN_TEXT_LEN=7`, `SEND_TIMEOUT_SEC=8`, `QUARANTINE_AFTER=3` /
`QUARANTINE_SEC=1800` (аккаунт после 3 подряд 401/403 — suspended/locked — уходит на паузу и делает одну проверку за паузу),
`STATUS_WORKING_SEC=180`, `STATUS_THROTTLE_SEC=1200`.

## Что уходит в коллектор

```json
{
  "content":            "текст реплая --https://настоящий-адрес-статьи --https://pbs.twimg.com/media/….jpg",
  "author":             "sha1-хэш ID автора",
  "username":           "screen_name",
  "created_at":         "2026-06-30T11:47:14.000Z",
  "collected_at":       "2026-06-30T11:47:21Z",
  "url":                "https://x.com/user/status/12345",
  "external_id":        "12345",
  "external_parent_id": "99999",
  "title":              "первые 50 символов текста",
  "domain":             "x.com",
  "metrics":            { "likes": 5, "retweets": 1, "replies": 0 }
}
```

`created_at` и `collected_at` — всегда UTC. Берутся только реплаи (посты и ретвиты отбрасываются), не старше `MAX_TWEET_AGE_SEC`,
с текстом не короче `MIN_TEXT_LEN`. Служебные ключи (начинающиеся с `_`) в коллектор не отправляются.

## «400 Bad Request» / queryId устарел

X периодически меняет queryId. Обновить без пересборки:

1. Chrome → DevTools → Network → XHR; на x.com сделай любой поиск.
2. В списке найди запрос `SearchByRawQuery`, из URL скопируй ID: `https://api.x.com/graphql/{ВОТ_ЭТО}/SearchByRawQuery`.
3. В `.env`: `QUERY_SEARCH_TIMELINE=новый_id`, затем `docker compose up -d`.

Если после этого ошибка остаётся, могли измениться переменные запроса (`variables`, relay-флаги) — они в `parser/endpoints.py`
(`SEARCH_RELAY_FLAGS`). Параметра `features` у `SearchByRawQuery` нет. Для сверки сохрани HAR (Network → Save all as HAR)
и сравни `variables` в запросе с тем, что собирает `search_timeline_variables()`.

## VLESS-ссылки (vless.conf)

У каждого аккаунта своя нода: `account_N = vless://…#тег`. Тег после `#` (например, `de2.trust.zone`) не меняется —
всё, что перед ним (UUID, адрес, SNI), может обновляться; `./update_nodes.sh` ищет ссылку в подписке именно по тегу.

Конфиг mihomo собирается при **старте** контейнера, а `vless.conf` монтируется в контейнеры отдельным файлом, поэтому
после правки перезапуска мало — нужно пересоздать ноду и её парсер:
`docker compose up -d --force-recreate --no-deps vpn_<имя> parser_<N>` (`update_nodes.sh` делает это сам).

## Безопасность

- Порты нод `127.0.0.1:10000…10040` слушают только localhost (на публичном сервере иначе это открытые прокси).
- noVNC в `login.sh` без пароля и по умолчанию доступен только с самого сервера — подключайся через SSH-туннель.
- `cookies/`, `vless.conf`, `.env`, ссылка подписки — учётные данные. Не коммить и не отправляй в чаты (`.gitignore` это учитывает).

## Известные особенности

- В поставляемом `docker-compose.yml` парсер N привязан к `account_(2N-1)` (parser_1→account_1, parser_2→account_3 …,
  parser_22→account_43). Сверь `ACCOUNT` у сервисов `vpn_*` со своим `vless.conf` — ключи должны существовать.
- Предел потока определяется самим запросом: пока все аккаунты ищут одно и то же, уникальных комментариев ограничивает
  выдача X, а не число аккаунтов (см. воронку в панели и `QUERIES`).
- Длинные посты (>280 символов) берутся из `full_text` и могут быть обрезаны.
- Мёртвые/suspended аккаунты автоматически на паузе, но заменять их приходится вручную (перелогин или другой аккаунт).

## Хаб: один контейнер на все ноды (`docker-compose.hub.yml`)

Вместо пары «vpn_X + parser_X» на каждый аккаунт — один контейнер `vpnhub` с одним mihomo.
Он скачивает подписку (`SUBSCRIPTION_URL` из `.env`, base64-список `vless://` и `hysteria2://`), и **каждой ноде даёт свой порт**
внутри docker-сети (`vpnhub:20000`, `vpnhub:20001`, …). Всё, что идёт на порт, выходит через эту ноду.
Порты наружу не публикуются. Порт закреплён за нодой навсегда (`hub_state/ports.json`): смена порядка в подписке или
переименование ноды его не меняют, новые ноды получают новые порты, порты пропавших не переиспользуются.

```bash
docker compose -f docker-compose.hub.yml up -d --build vpnhub
docker logs -f vpnhub                      # «подписка: нод N», «✅ готово»
./hubctl.sh nodes                          # ноды: #номер, порт, тип, сервер, тег
./hubctl.sh nodes DE                       # фильтр по тегу/серверу
./hubctl.sh check all                      # задержка до x.com через каждую ноду (живые/мёртвые)
./hubctl.sh exit "#1"                      # реальный выходной IP и страна ноды
```

**Все парсеры в одном контейнере.** Сервис `parsers` запускает `runner.py`: он ищет `cookies/cookies_N.json`, для каждого
аккаунта стартует свой процесс `main.py` (свой `PARSER_INDEX`, куки, нода, запрос) и перезапускает его с нарастающей
паузой при падении. Дедупликация, статусы и панель работают как раньше (общая папка `status`). Логи в одном потоке с
префиксом `[pN]`: `docker logs -f parsers | grep "\[p7\]"`. Какая нода у аккаунта N: `bindings.conf` → `NODE_N` в `.env` →
ссылка `account_N` из `vless.conf` (то есть та же нода, с которой делался логин). Аккаунт без привязки или с нодой, которой нет в
подписке, пропускается / ждёт 10 минут и пробует снова, причина — в логе.

```bash
touch bindings.conf
ACCOUNTS=1-3 docker compose -f docker-compose.hub.yml up -d --build parsers   # сначала три аккаунта
docker stats --no-stream parsers                                                # память: умножь на число аккаунтов
docker compose -f docker-compose.hub.yml up -d --build parsers                  # потом все
```

**Логин через хаб.** `./login.sh N` сам видит запущенный `vpnhub` и входит через ту же ноду, через которую потом будет ходить парсер
(нода: `bindings.conf` → `account_N` из `vless.conf` → `NODE=…`). Тот же адрес noVNC, тот же SSH-туннель, vless-ключи в
контейнер логина больше не нужны. Разовая смена ноды: `NODE=ip:1.2.3.4 ./login.sh 5`; принудительно без хаба — `HUB=0 ./login.sh 5`.
С `--start` перезапускается только процесс этого аккаунта внутри `parsers` (через файл `status/runner_cmd/restart_N`, ~5 с),
остальные 40 не трогаются. Новые `cookies_N.json` тоже подхватываются без перезапуска контейнера.

```bash
./login.sh 7 --start
docker logs -f parsers 2>&1 | grep "\[p7\]"
```

**Привязка парсера к ноде** — переменная `NODE` у парсера: `#12` (номер), `port:20011`, `ip:1.2.3.4` (адрес сервера из конфига)
или уникальный кусок тега. Парсер на старте спрашивает у хаба порт и ставит `HTTP_PROXY=http://vpnhub:<порт>`.
Если запрос неоднозначен или ноды нет — парсер сразу падает с понятной ошибкой. Без `NODE` всё работает по-старому
(прокси `127.0.0.1:7890` в сети vpn-контейнера).

Что делает хаб сам: битые ноды (например, неверный ключ REALITY) выкидывает по одной с записью в лог и `hub_state/bad_nodes.json`,
остальные работают; подписку перечитывает раз в `SUB_REFRESH_SEC` (6 ч) и горячо перезагружает mihomo, только если набор нод
изменился; если сайт подписки недоступен — берёт сохранённую копию. Не поддерживается: ноды не vless/hysteria2 (vmess, trojan, ss)
и vless с транспортом xhttp/h2 — они пропускаются, причины видны в логе.

Тесты разбора подписки: `cd hub && python3 -m unittest discover -s tests -v`.

## Меньше риска бана
- `referer` поисковых запросов теперь как у настоящего клиента: `https://x.com/search?q=<запрос>&src=typed_query&f=live`.
- **Тихие часы** (по умолчанию выключены): `QUIET_HOURS=1-6` в `.env` — ночью по местному времени ноды аккаунта он не опрашивает X.
  Границы у каждого аккаунта и каждой ночи слегка разные (`QUIET_JITTER_MIN`, по умолчанию ±40 мин). Спящий аккаунт выпадает из
  общей очереди, остальные автоматически опрашивают чаще (в пределах своего лимита), в панели состояние `quiet`.
  Пояс берётся из `meta_N.json` (логин через `login.sh`), иначе `QUIET_TZ` (например `Europe/Moscow`), иначе UTC.
