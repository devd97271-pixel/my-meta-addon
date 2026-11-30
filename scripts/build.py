#!/usr/bin/env python3
"""Meta-only Stremio/Nuvio addon, built into ./docs for GitHub Pages.

For every title it writes docs/meta/<type>/<id>.json with:
  - trailers (TMDB, original language first; YouTube search as fallback)
  - India age rating (TMDB release_dates / content_ratings, region IN)
  - Streaming platforms in India (TMDB watch providers, JustWatch as fallback)
Title list = your existing catalog addon (config "source_addon") + TMDB trending/popular lists.
"""
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
TMDB_KEY = os.environ.get("TMDB_API_KEY", "")
YT_KEY = os.environ.get("YOUTUBE_API_KEY", "")
COUNTRY = CFG.get("country", "IN").upper()
TRAILER_LANG = str(CFG.get("trailer_language", "original")).lower()
MAX_TITLES = int(CFG.get("max_titles", 400))
LIST_PAGES = int(CFG.get("list_pages", 3))
YT_LIMIT = int(CFG.get("youtube_search_limit", 80))
JW_LIMIT = int(CFG.get("justwatch_limit", 150))
SOURCE_ADDON = str(CFG.get("source_addon", "")).rstrip("/")

OUT = ROOT / "docs"
CACHE_FILE = ROOT / "data" / "cache.json"
REFRESH_DAYS = 3
IMG_LANGS = "en,null,hi,bn,ta,te,ml,kn,mr,pa,gu,ur,or,as,ko,ja,zh,th,id,es,fr,de,it,pt,ru,tr,ar"
VIDEO_LANGS = IMG_LANGS
LANG_NAMES = {"en": "English", "hi": "Hindi", "bn": "Bengali", "ta": "Tamil", "te": "Telugu",
              "ml": "Malayalam", "kn": "Kannada", "mr": "Marathi", "pa": "Punjabi", "gu": "Gujarati",
              "ur": "Urdu", "ko": "Korean", "ja": "Japanese", "zh": "Chinese", "th": "Thai",
              "id": "Indonesian", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian",
              "pt": "Portuguese", "ru": "Russian", "tr": "Turkish", "ar": "Arabic"}
LANG_ALIAS = {"cn": "zh"}
JW_URL = "https://apis.justwatch.com/graphql"

S = requests.Session()
S.headers["User-Agent"] = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
CACHE = json.loads(CACHE_FILE.read_text(encoding="utf-8")) if CACHE_FILE.exists() else {}
LOCK = threading.Lock()
TL = threading.local()
COUNT = {"yt": 0, "jw": 0, "jw_fail": 0}
NOTES = []
WRITTEN = []


def log(*a):
    print(*a, flush=True)


def note(*a):
    msg = " ".join(str(x) for x in a)
    print(msg, flush=True)
    with LOCK:
        NOTES.append(msg[:240])


def tmdb(path, **params):
    headers = {}
    if TMDB_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_KEY}"
    else:
        params["api_key"] = TMDB_KEY
    last = None
    for attempt in range(4):
        try:
            r = S.get("https://api.themoviedb.org/3" + path, params=params, headers=headers, timeout=30)
            if r.status_code in (429, 500, 502, 503, 504):
                last = requests.HTTPError(f"TMDB HTTP {r.status_code}")
                time.sleep(min(1.5 * (attempt + 1), 10))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.ConnectionError, requests.Timeout) as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def norm_u(s):
    return re.sub(r"[\W_]+", "", (s or "").lower())


TRAILER_WORDS = ["trailer", "teaser", "promo", "official video", "ट्रेलर", "ट्रैलर", "টিজার", "ট্রেলার",
                 "ட்ரெய்லர்", "டீசர்", "ట్రైలర్", "టీజర్", "ട്രെയിലർ", "ടീസർ", "ಟ್ರೈಲರ್", "ಟೀಸರ್",
                 "ટ્રેલર", "ਟ੍ਰੇਲਰ", "예고편", "티저", "予告", "ティザー", "预告", "預告",
                 "ตัวอย่าง", "treyler", "tráiler", "bande-annonce", "bande annonce", "anteprima",
                 "трейлер", "تريلر", "إعلان"]


# ---------------------------------------------------------------- which titles
def ids_from_source_addon():
    """Reads the catalogs of your existing addon and returns [(kind, tmdb_id)]."""
    out = []
    if not SOURCE_ADDON:
        return out
    try:
        man = S.get(SOURCE_ADDON + "/manifest.json", timeout=30).json()
    except Exception as e:
        note("source_addon manifest failed:", e)
        return out
    for cat in man.get("catalogs", []):
        try:
            metas = S.get(f"{SOURCE_ADDON}/catalog/{cat['type']}/{cat['id']}.json", timeout=30).json().get("metas", [])
        except Exception as e:
            note("source catalog failed:", cat.get("id"), e)
            continue
        for m in metas:
            mid = str(m.get("id", ""))
            kind = "movie" if cat["type"] == "movie" else "tv"
            if mid.startswith("tmdb:"):
                try:
                    out.append((kind, int(mid.split(":")[1])))
                except ValueError:
                    pass
            elif mid.startswith("tt"):
                try:
                    f = tmdb(f"/find/{mid}", external_source="imdb_id")
                    res = f.get("movie_results" if kind == "movie" else "tv_results", [])
                    if res:
                        out.append((kind, res[0]["id"]))
                except Exception:
                    pass
    return out


def ids_from_tmdb_lists():
    lists = [("movie", "/trending/movie/week"), ("tv", "/trending/tv/week"),
             ("movie", "/movie/popular"), ("movie", "/movie/now_playing"), ("movie", "/movie/upcoming"),
             ("tv", "/tv/popular"), ("tv", "/tv/on_the_air")]
    out = []
    for kind, path in lists:
        for page in range(1, LIST_PAGES + 1):
            try:
                res = tmdb(path, region=COUNTRY, page=page, language="en-US").get("results", [])
            except Exception as e:
                note("TMDB list failed:", path, e)
                break
            out += [(kind, r["id"]) for r in res]
    return out


def collect_ids():
    seen, out = set(), []
    for kind, tid in ids_from_source_addon() + ids_from_tmdb_lists():
        if (kind, tid) not in seen:
            seen.add((kind, tid))
            out.append((kind, tid))
    return out[:MAX_TITLES]
# ---------------------------------------------------------------- pieces of meta
def norm_cert(c):
    c = (c or "").strip()
    if c.upper().startswith("UA") and not c.upper().startswith("U/A"):
        c = "U/A" + c[2:]
    return c


def india_cert(kind, d):
    try:
        if kind == "movie":
            for c in (d.get("release_dates") or {}).get("results", []):
                if c.get("iso_3166_1") == COUNTRY:
                    certs = [x for x in c.get("release_dates", []) if x.get("certification")]
                    certs.sort(key=lambda x: (x.get("type") != 3, x.get("release_date", "")))
                    if certs:
                        return norm_cert(certs[0]["certification"])
        else:
            for c in (d.get("content_ratings") or {}).get("results", []):
                if c.get("iso_3166_1") == COUNTRY and c.get("rating"):
                    return norm_cert(c["rating"])
    except Exception:
        pass
    return ""


def best_logo(d):
    logos = [l for l in (d.get("images") or {}).get("logos", [])
             if (l.get("file_path") or "").lower().endswith(".png")]
    orig = (d.get("original_language") or "").lower()

    def rank(l):
        iso = l.get("iso_639_1")
        pref = 3 if iso == orig else 2 if iso == "en" else 1 if iso is None else 0
        return (pref, l.get("vote_average") or 0, l.get("width") or 0)

    logos.sort(key=rank, reverse=True)
    return logos[0]["file_path"] if logos else None


def img(path, size="w500"):
    return f"https://image.tmdb.org/t/p/{size}{path}" if path else None


def tmdb_providers(d):
    res = ((d.get("watch/providers") or {}).get("results") or {}).get(COUNTRY) or {}
    names = []
    for key in ("flatrate", "free", "ads"):
        for p in res.get(key, []) or []:
            if p["provider_name"] not in names:
                names.append(p["provider_name"])
    return names


JW_Q = """query Q($country: Country!, $language: Language!, $q: String!, $first: Int!) {
  popularTitles(country: $country, first: $first, filter: {searchQuery: $q}) {
    edges { node { objectType
      content(country: $country, language: $language) { title externalIds { tmdbId } }
      offers(country: $country, platform: WEB) { monetizationType package { clearName } } } } } }"""


def jw_providers(title, tmdb_id, kind):
    """Best effort: JustWatch has no public API, so this can stop working at any time."""
    with LOCK:
        if COUNT["jw"] >= JW_LIMIT or COUNT["jw_fail"] >= 3:
            return []
        COUNT["jw"] += 1
    try:
        r = S.post(JW_URL, json={"query": JW_Q, "variables": {
            "country": COUNTRY, "language": "en", "q": title, "first": 8}}, timeout=40)
        r.raise_for_status()
        j = r.json()
        if j.get("errors") and not j.get("data"):
            raise RuntimeError(j["errors"][0].get("message", "JustWatch error"))
        want = "MOVIE" if kind == "movie" else "SHOW"
        for e in j["data"]["popularTitles"]["edges"]:
            n = e.get("node") or {}
            ext = ((n.get("content") or {}).get("externalIds") or {})
            if n.get("objectType") == want and str(ext.get("tmdbId")) == str(tmdb_id):
                names = []
                for o in n.get("offers") or []:
                    if o.get("monetizationType") in ("FLATRATE", "FREE", "ADS"):
                        nm = (o.get("package") or {}).get("clearName")
                        if nm and nm not in names:
                            names.append(nm)
                return names
        return []
    except Exception as e:
        with LOCK:
            COUNT["jw_fail"] += 1
        note("JustWatch failed:", e)
        return []


def yt_search(d, title, year, lang):
    """Original language only. Returns a YouTube id or None, never a dubbed trailer."""
    if not YT_KEY:
        return None
    ck = f"yt3:{norm_u(title)}:{year}:{lang}"
    hit = CACHE.get(ck)
    if hit and time.time() - hit["t"] < 30 * 86400:
        return hit.get("id")
    with LOCK:
        if COUNT["yt"] >= YT_LIMIT:
            TL.retry = True
            return None
        COUNT["yt"] += 1
    q = f"{title} {year} official trailer {LANG_NAMES.get(lang, '')}".strip()
    try:
        r = S.get("https://www.googleapis.com/youtube/v3/search", params={
            "part": "snippet", "q": q, "type": "video", "maxResults": 10, "videoEmbeddable": "true",
            "relevanceLanguage": lang, "key": YT_KEY}, timeout=30)
        r.raise_for_status()
        items = r.json().get("items", [])
        ids = [it["id"]["videoId"] for it in items]
        info = {}
        if ids:
            rv = S.get("https://www.googleapis.com/youtube/v3/videos", params={
                "part": "snippet", "id": ",".join(ids), "key": YT_KEY}, timeout=30)
            rv.raise_for_status()
            for v in rv.json().get("items", []):
                info[v["id"]] = v.get("snippet", {})
        names = {n for n in (norm_u(title), norm_u(d.get("original_title") or d.get("original_name"))) if n}
        own = (title + " " + (d.get("original_title") or d.get("original_name") or "")).lower()
        other = [n.lower() for code, n in LANG_NAMES.items() if code != lang]
        vid = None
        for it in items:
            vid_id = it["id"]["videoId"]
            sn = info.get(vid_id) or it.get("snippet", {})
            t = sn.get("title") or ""
            tl = t.lower()
            nt = norm_u(t)
            if not any(n in nt for n in names):
                continue
            if not any(w in tl for w in TRAILER_WORDS):
                continue
            if "dub" in tl or "डब" in tl:
                continue
            if any(n in tl and n not in own for n in other):
                continue
            al = (sn.get("defaultAudioLanguage") or "").lower()
            if al and al.split("-")[0] != lang:
                continue
            vid = vid_id
            break
        with LOCK:
            CACHE[ck] = {"t": time.time(), "id": vid}
        return vid
    except Exception as e:
        TL.retry = True
        note("YouTube search failed:", e)
        return None


def pick_trailers(d, title, year):
    """1) TMDB trailer in the ORIGINAL language  2) else YouTube search (original language only).
    Never English / dubbed. If both fail there is no trailer."""
    vids = [v for v in (d.get("videos") or {}).get("results", [])
            if v.get("site") == "YouTube" and v.get("key")]

    def rank(v):
        return (bool(v.get("official")), v.get("published_at") or "")

    orig = (d.get("original_language") or "en").lower()
    want = LANG_ALIAS.get(orig, orig) if TRAILER_LANG == "original" else TRAILER_LANG

    def of(types):
        return sorted([v for v in vids if (v.get("iso_639_1") or "").lower() == want and v.get("type") in types],
                      key=rank, reverse=True)

    picked = of(("Trailer",)) or of(("Teaser",))
    if picked:
        return [v["key"] for v in picked[:3]]
    vid = yt_search(d, title, year, want)
    return [vid] if vid else []
def series_videos(tid, mid, d):
    seasons = [s["season_number"] for s in d.get("seasons", []) if s.get("season_number", 0) > 0]
    videos = []
    for i in range(0, len(seasons), 15):
        chunk = seasons[i:i + 15]
        dd = tmdb(f"/tv/{tid}", append_to_response=",".join(f"season/{n}" for n in chunk), language="en-US")
        for n in chunk:
            for ep in (dd.get(f"season/{n}") or {}).get("episodes", []):
                if not ep.get("air_date"):
                    continue
                videos.append({
                    "id": f"{mid}:{n}:{ep['episode_number']}",
                    "title": ep.get("name") or f"Episode {ep['episode_number']}",
                    "season": n, "episode": ep["episode_number"],
                    "released": ep["air_date"] + "T00:00:00.000Z",
                    "overview": ep.get("overview") or "",
                    "thumbnail": img(ep.get("still_path"), "w300"),
                })
    return videos


# ---------------------------------------------------------------- one title
def process(kind, tid):
    TL.retry = False
    extra = "credits,videos,external_ids,images,watch/providers," + (
        "release_dates" if kind == "movie" else "content_ratings")
    d = tmdb(f"/{kind}/{tid}", append_to_response=extra, language="en-US",
             include_image_language=IMG_LANGS, include_video_language=VIDEO_LANGS)
    title = d.get("title") or d.get("name") or ""
    date = (d.get("release_date") or d.get("first_air_date") or "")[:10]
    year = date[:4]
    imdb = d.get("imdb_id") or (d.get("external_ids") or {}).get("imdb_id")
    mid = imdb or f"tmdb:{tid}"
    stype = "movie" if kind == "movie" else "series"

    cert = india_cert(kind, d)
    providers = tmdb_providers(d)
    if not providers:
        providers = jw_providers(title, tid, kind)
    trailers = pick_trailers(d, title, year)

    lines = []
    if cert:
        lines.append(f"Age rating (India): {cert}")
    if providers:
        lines.append("Streaming in India: " + ", ".join(providers))
    desc = d.get("overview") or ""
    if lines:
        desc = (desc + "\n\n" if desc else "") + "\n".join(lines)
        if providers:
            desc += "\n(Streaming data: TMDB / JustWatch)"

    cast = [c["name"] for c in (d.get("credits") or {}).get("cast", [])[:10]]
    meta = {
        "id": mid, "type": stype, "name": title,
        "poster": img(d.get("poster_path")),
        "background": img(d.get("backdrop_path"), "w1280"),
        "logo": img(best_logo(d)),
        "description": desc,
        "releaseInfo": year,
        "genres": [g["name"] for g in d.get("genres", [])],
        "cast": cast,
        "trailers": [{"source": k, "type": "Trailer"} for k in trailers],
    }
    if d.get("vote_average"):
        meta["imdbRating"] = str(round(d["vote_average"], 1))
    if date:
        meta["released"] = date + "T00:00:00.000Z"
    if kind == "movie":
        if d.get("runtime"):
            meta["runtime"] = f"{d['runtime']} min"
        crew = (d.get("credits") or {}).get("crew", [])
        meta["director"] = [c["name"] for c in crew if c.get("job") == "Director"][:3]
    else:
        ert = d.get("episode_run_time") or []
        if ert:
            meta["runtime"] = f"{ert[0]} min"
        meta["director"] = [c["name"] for c in d.get("created_by", [])][:3]
        meta["videos"] = series_videos(tid, mid, d)
    sub = OUT / "meta" / stype
    sub.mkdir(parents=True, exist_ok=True)
    (sub / f"{mid}.json").write_text(json.dumps({"meta": meta}, ensure_ascii=False), encoding="utf-8")
    if not getattr(TL, "retry", False):  # YouTube search could not run -> try this title again next run
        with LOCK:
            CACHE[f"done:{kind}:{tid}"] = time.time()
    return {"id": mid, "title": title, "cert": cert, "providers": len(providers), "trailers": len(trailers)}


def main():
    if not TMDB_KEY:
        sys.exit("TMDB_API_KEY missing")
    ids = collect_ids()
    log("Titles:", len(ids))
    todo = []
    for kind, tid in ids:
        t = CACHE.get(f"done:{kind}:{tid}")
        if not t or time.time() - t > REFRESH_DAYS * 86400:
            todo.append((kind, tid))
    log("To build:", len(todo))
    results = []

    def run(item):
        try:
            return process(*item)
        except Exception as e:
            note("title failed", item, e)
            return None

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = [r for r in ex.map(run, todo) if r]

    OUT.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": "community.india.meta",
        "version": f"1.0.{int(time.time()) // 3600}",
        "name": "India Meta (trailers, India rating, streaming)",
        "description": "Meta addon: original-language trailers, India age rating, streaming platforms in India.",
        "resources": [{"name": "meta", "types": ["movie", "series"], "idPrefixes": ["tt", "tmdb:"]}],
        "types": ["movie", "series"],
        "catalogs": [],
        "behaviorHints": {"configurable": False},
    }
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    (OUT / "index.html").write_text(
        "<h3>India Meta addon</h3><p>Add <code>manifest.json</code> of this site in Nuvio addons.</p>",
        encoding="utf-8")
    (OUT / ".nojekyll").write_text("", encoding="utf-8")
    (OUT / "status.json").write_text(json.dumps({
        "built_now": len(results),
        "with_trailer": sum(1 for r in results if r["trailers"]),
        "with_india_rating": sum(1 for r in results if r["cert"]),
        "with_streaming": sum(1 for r in results if r["providers"]),
        "youtube_searches": COUNT["yt"], "justwatch_lookups": COUNT["jw"],
        "notes": NOTES[-60:]}, indent=1), encoding="utf-8")
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(CACHE), encoding="utf-8")
    log("Done:", len(results), "titles built")


# ---------------------------------------------------------------- JustWatch v2: slow, safe, remembers results (overrides the older version above)
_JW_LOCK = threading.Lock()
_JW_STATE = {"last": 0.0, "bad": 0}
_tmdb_providers_orig = tmdb_providers


def tmdb_providers(d):
    TL.date = (d.get("release_date") or d.get("first_air_date") or "")[:10]
    return _tmdb_providers_orig(d)


def jw_providers(title, tmdb_id, kind):
    """Best effort. One request at a time, 1.5 s apart. Skips titles released in the last 30 days.
    Failed lookups are retried on the next run; good answers are remembered for 7 days."""
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * 86400))
    date = getattr(TL, "date", "")
    if date and date > cutoff:
        return []
    ck = f"jw:{kind}:{tmdb_id}"
    hit = CACHE.get(ck)
    if hit and time.time() - hit["t"] < 7 * 86400:
        return hit["n"]
    with _JW_LOCK:
        if COUNT["jw"] >= JW_LIMIT or _JW_STATE["bad"] >= 5:
            TL.retry = True
            return []
        COUNT["jw"] += 1
        for attempt in range(2):
            wait = 1.5 - (time.time() - _JW_STATE["last"])
            if wait > 0:
                time.sleep(wait)
            _JW_STATE["last"] = time.time()
            try:
                r = S.post(JW_URL, json={"query": JW_Q, "variables": {
                    "country": COUNTRY, "language": "en", "q": title, "first": 8}}, timeout=40)
                if r.status_code == 429:
                    time.sleep(20)
                    continue
                r.raise_for_status()
                j = r.json()
                if j.get("errors") and not j.get("data"):
                    raise RuntimeError(j["errors"][0].get("message", "JustWatch error"))
                want = "MOVIE" if kind == "movie" else "SHOW"
                names = []
                for e in j["data"]["popularTitles"]["edges"]:
                    n = e.get("node") or {}
                    ext = ((n.get("content") or {}).get("externalIds") or {})
                    if n.get("objectType") == want and str(ext.get("tmdbId")) == str(tmdb_id):
                        for o in n.get("offers") or []:
                            if o.get("monetizationType") in ("FLATRATE", "FREE", "ADS"):
                                nm = (o.get("package") or {}).get("clearName")
                                if nm and nm not in names:
                                    names.append(nm)
                        break
                _JW_STATE["bad"] = 0
                CACHE[ck] = {"t": time.time(), "n": names}
                return names
            except Exception as e:
                note("JustWatch failed:", e)
                break
        _JW_STATE["bad"] += 1
        TL.retry = True
        return []


# ---------------------------------------------------------------- stop YouTube for this run once the daily quota is used up
_yt_search_orig = yt_search
_YT_STATE = {"dead": False, "bad": 0}


def yt_search(d, title, year, lang):
    if _YT_STATE["dead"]:
        TL.retry = True
        return None
    before = sum(1 for n in NOTES if n.startswith("YouTube search failed"))
    res = _yt_search_orig(d, title, year, lang)
    after = sum(1 for n in NOTES if n.startswith("YouTube search failed"))
    if after > before:
        _YT_STATE["bad"] += 1
        if _YT_STATE["bad"] >= 3:
            _YT_STATE["dead"] = True
            note("YouTube stopped for this run (daily quota used up). Titles will be retried next run.")
    elif res is not None:
        _YT_STATE["bad"] = 0
    return res


if __name__ == "__main__":
    main()
