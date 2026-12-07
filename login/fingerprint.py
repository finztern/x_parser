"""
fingerprint.py — уникальный, но правдоподобный «отпечаток» для каждого аккаунта.

Что делаем:
  * локаль / Accept-Language / таймзона / геопозиция — берём из страны ВЫХОДНОГО IP ноды
    (то есть аккаунт с нодой Франции выглядит как француз, а не как «ru-RU из Хельсинки»);
  * размер экрана, число ядер, объём памяти, WebGL vendor/renderer, соль для canvas —
    случайные, но один раз выбранные и сохранённые (profiles/N/fingerprint.json),
    так что у аккаунта они постоянны между запусками и различаются между аккаунтами.

User-Agent и версию Chrome НЕ подменяем — это настоящий Chrome из контейнера,
подмена UA под другую версию/ОС только создаёт несоответствия.
"""
import json
import random
import secrets

# (width, height, weight)
RESOLUTIONS = [
    (1920, 1080, 5),
    (1536, 864, 3),
    (1440, 900, 2),
    (1366, 768, 2),
    (1600, 900, 2),
    (1680, 1050, 1),
]

CORES = [(4, 2), (6, 2), (8, 5), (12, 3), (16, 2)]
MEMORY = [(4, 2), (8, 6)]

# Правдоподобные WebGL-строки для Linux-десктопов (Chrome через ANGLE)
GPUS = [
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), OpenGL 4.6 (Core Profile) Mesa 23.2.1)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) UHD Graphics 630 (CFL GT2), OpenGL 4.6 (Core Profile) Mesa 24.0.5)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) Iris(R) Xe Graphics (TGL GT2), OpenGL 4.6 (Core Profile) Mesa 23.3.5)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Mesa Intel(R) HD Graphics 530 (SKL GT2), OpenGL 4.6 (Core Profile) Mesa 22.3.6)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 580 Series (polaris10, LLVM 15.0.7, DRM 3.54, 6.1.0-18-amd64), OpenGL 4.6 (Core Profile) Mesa 22.3.6)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon Graphics (renoir, LLVM 15.0.7, DRM 3.49, 6.1.0-13-amd64), OpenGL 4.6 (Core Profile) Mesa 22.3.6)"),
    ("Google Inc. (NVIDIA Corporation)", "ANGLE (NVIDIA Corporation, NVIDIA GeForce GTX 1660/PCIe/SSE2, OpenGL 4.5.0 NVIDIA 535.154.05)"),
    ("Google Inc. (NVIDIA Corporation)", "ANGLE (NVIDIA Corporation, NVIDIA GeForce RTX 3060/PCIe/SSE2, OpenGL 4.5.0 NVIDIA 550.54.14)"),
    ("Google Inc. (NVIDIA Corporation)", "ANGLE (NVIDIA Corporation, NVIDIA GeForce GTX 1050 Ti/PCIe/SSE2, OpenGL 4.5.0 NVIDIA 535.171.04)"),
]

# страна (ISO-2) -> locale
LOCALES = {
    "US": "en-US", "GB": "en-GB", "CA": "en-CA", "AU": "en-AU", "NZ": "en-NZ", "IE": "en-IE",
    "IN": "en-IN", "SG": "en-SG", "ZA": "en-ZA", "PH": "en-PH",
    "FR": "fr-FR", "LU": "fr-LU", "BE": "nl-BE", "NL": "nl-NL",
    "DE": "de-DE", "AT": "de-AT", "CH": "de-CH", "LI": "de-LI",
    "ES": "es-ES", "MX": "es-MX", "AR": "es-AR", "CL": "es-CL", "CO": "es-CO",
    "PT": "pt-PT", "BR": "pt-BR", "IT": "it-IT",
    "PL": "pl-PL", "CZ": "cs-CZ", "SK": "sk-SK", "HU": "hu-HU", "RO": "ro-RO", "MD": "ro-MD",
    "BG": "bg-BG", "GR": "el-GR", "CY": "el-CY", "HR": "hr-HR", "SI": "sl-SI", "RS": "sr-RS",
    "BA": "bs-BA", "MK": "mk-MK", "AL": "sq-AL", "UA": "uk-UA", "LV": "lv-LV", "LT": "lt-LT",
    "EE": "et-EE", "FI": "fi-FI", "SE": "sv-SE", "NO": "nb-NO", "DK": "da-DK", "IS": "is-IS",
    "TR": "tr-TR", "IL": "he-IL", "AM": "hy-AM", "GE": "ka-GE", "AZ": "az-AZ", "KZ": "ru-KZ",
    "AE": "ar-AE", "JP": "ja-JP", "KR": "ko-KR", "HK": "zh-HK", "TW": "zh-TW",
    "MY": "ms-MY", "TH": "th-TH", "ID": "id-ID", "VN": "vi-VN",
}


def locale_for(cc: str) -> str:
    return LOCALES.get((cc or "").upper(), "en-US")


def accept_languages(locale: str) -> str:
    """fr-FR -> 'fr-FR,fr,en-US,en' (так выглядит обычный пользователь с английским вторым языком)."""
    lang = locale.split("-")[0]
    out = [locale]
    if lang != locale:
        out.append(lang)
    if lang == "en":
        for x in ("en-US", "en"):
            out.append(x)
    else:
        out += ["en-US", "en"]
    seen, res = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            res.append(x)
    return ",".join(res)


def _weighted(rng: random.Random, items):
    values = [i[:-1] if len(i) > 2 else i[0] for i in items]
    weights = [i[-1] for i in items]
    return rng.choices(values, weights=weights, k=1)[0]


def build(geo: dict, seed: str | None = None) -> dict:
    """geo: {ip, cc, country, city, lat, lon, tz}"""
    seed = seed or secrets.token_hex(8)
    rng = random.Random(seed)

    w, h = _weighted(rng, RESOLUTIONS)
    cores = _weighted(rng, CORES)
    memory = _weighted(rng, MEMORY)
    gl_vendor, gl_renderer = rng.choice(GPUS)

    locale = locale_for(geo.get("cc", ""))

    lat = lon = None
    if geo.get("lat") is not None and geo.get("lon") is not None:
        # IP-геолокация приблизительная; чуть «разносим» точку, чтобы аккаунты не стояли в одной координате
        lat = round(float(geo["lat"]) + rng.uniform(-0.03, 0.03), 5)
        lon = round(float(geo["lon"]) + rng.uniform(-0.03, 0.03), 5)

    return {
        "seed": seed,
        "screen": [w, h],
        "cores": cores,
        "memory": memory,
        "gl_vendor": gl_vendor,
        "gl_renderer": gl_renderer,
        "canvas_seed": rng.randrange(1, 2**31),
        "locale": locale,
        "accept_lang": accept_languages(locale),
        "tz": geo.get("tz") or None,
        "geolocation": ({"latitude": lat, "longitude": lon, "accuracy": rng.choice([20, 35, 65, 100])}
                        if lat is not None else None),
        "exit": {k: geo.get(k) for k in ("ip", "cc", "country", "city")},
    }


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path, data: dict):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


_INIT_JS = r"""
(() => {
  const P = __PARAMS__;
  const nat = (fn) => new Proxy(fn, {});            // toString() у Proxy выглядит как native code
  const defGetter = (obj, prop, value) => {
    try {
      Object.defineProperty(obj, prop, {
        get: nat(function () { return value; }),
        set: undefined, enumerable: true, configurable: true,
      });
    } catch (e) {}
  };

  defGetter(Navigator.prototype, 'hardwareConcurrency', P.cores);
  defGetter(Navigator.prototype, 'deviceMemory', P.memory);

  // ── WebGL vendor / renderer ───────────────────────────────
  const patchGL = (proto) => {
    if (!proto || !proto.getParameter) return;
    const orig = proto.getParameter;
    proto.getParameter = new Proxy(orig, {
      apply(target, self, args) {
        if (args[0] === 37445) return P.glVendor;     // UNMASKED_VENDOR_WEBGL
        if (args[0] === 37446) return P.glRenderer;   // UNMASKED_RENDERER_WEBGL
        return Reflect.apply(target, self, args);
      },
    });
  };
  if (window.WebGLRenderingContext) patchGL(WebGLRenderingContext.prototype);
  if (window.WebGL2RenderingContext) patchGL(WebGL2RenderingContext.prototype);

  // ── Canvas: детерминированный микро-шум (одинаковый вход -> одинаковый выход) ──
  const noisify = (imageData) => {
    const d = imageData.data;
    for (let i = 0; i < d.length; i += 4) {
      const h = Math.imul((i >>> 2) ^ P.canvasSeed, 2654435761) >>> 0;
      if ((h & 0xff) < 3) d[i + ((h >>> 8) % 3)] ^= 1;
    }
    return imageData;
  };
  const C2D = window.CanvasRenderingContext2D && CanvasRenderingContext2D.prototype;
  const CE = window.HTMLCanvasElement && HTMLCanvasElement.prototype;
  if (C2D && CE) {
    const origGet = C2D.getImageData;
    C2D.getImageData = new Proxy(origGet, {
      apply(target, self, args) { return noisify(Reflect.apply(target, self, args)); },
    });
    const noisyCopy = (src) => {
      const w = src.width, h = src.height;
      if (!w || !h || w * h > 4e6) return null;
      const c = document.createElement('canvas');
      c.width = w; c.height = h;
      const x = c.getContext('2d');
      x.drawImage(src, 0, 0);
      x.putImageData(noisify(origGet.call(x, 0, 0, w, h)), 0, 0);
      return c;
    };
    const origURL = CE.toDataURL;
    CE.toDataURL = new Proxy(origURL, {
      apply(target, self, args) {
        try { const c = noisyCopy(self); if (c) return Reflect.apply(target, c, args); } catch (e) {}
        return Reflect.apply(target, self, args);
      },
    });
    const origBlob = CE.toBlob;
    CE.toBlob = new Proxy(origBlob, {
      apply(target, self, args) {
        try { const c = noisyCopy(self); if (c) return Reflect.apply(target, c, args); } catch (e) {}
        return Reflect.apply(target, self, args);
      },
    });
  }
})();
"""


def init_script(fpd: dict) -> str:
    params = {
        "cores": fpd["cores"],
        "memory": fpd["memory"],
        "glVendor": fpd["gl_vendor"],
        "glRenderer": fpd["gl_renderer"],
        "canvasSeed": fpd["canvas_seed"],
    }
    return _INIT_JS.replace("__PARAMS__", json.dumps(params))
