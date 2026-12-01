#!/usr/bin/env python3
"""週間トレンドまとめの収集・集計スクリプト（標準ライブラリのみ）。

無料で使える次のソースから「いま話題の言葉」を集め、週（月曜始まり・JST）ごとに
ジャンル別のランキングへまとめる。

  - Googleトレンド 急上昇ワード（RSS）……… 実行のたびに取得
  - Wikipedia日本語版 閲覧数ランキング ……… 前日分を1日1回（過去分もさかのぼれる）
  - はてなブックマーク カテゴリ別人気エントリー（RSS）… 実行のたびに取得

ジャンルは Wikipedia の説明文・カテゴリ、関連ニュースの見出しとURL、
trends/genres.json の辞書から判定する。

出力:
  trends/snapshots/YYYY-Www.json  その週の生データ（実行のたびに追記）
  trends/weekly/YYYY-Www.json     週次集計（画面が読む）
  trends/weekly/index.json        集計済みの週の一覧・ソースの取得状況
  trends/wiki_cache.json          Wikipedia の説明文・カテゴリのキャッシュ

使い方:
  python scripts/update_trends.py                   # 収集して、今週と先週を集計
  python scripts/update_trends.py --backfill-wiki 56  # Wikipediaを過去56日分さかのぼって集計
  python scripts/update_trends.py --no-fetch          # 収集せずに全週を集計し直す

GitHub Actions（.github/workflows/update_trends.yml）から3時間ごとに実行される。
取得に失敗したソースは index.json の sources に理由を残し、他のソースは続行する。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TDIR = os.path.join(ROOT, "trends")
SNAP_DIR = os.path.join(TDIR, "snapshots")
WEEK_DIR = os.path.join(TDIR, "weekly")
CACHE_PATH = os.path.join(TDIR, "wiki_cache.json")
INDEX_PATH = os.path.join(WEEK_DIR, "index.json")

JST = dt.timezone(dt.timedelta(hours=9))
UA = os.environ.get("TRENDS_USER_AGENT",
                    "WeeklyTrendsCollector/0.1 (personal, non-commercial; python-urllib)")
TIMEOUT = 25
HISTORY_WEEKS = 8           # 画面に出す週ごとの推移
WIKI_CACHE_DAYS = 45        # Wikipediaの説明文・カテゴリを取り直す間隔
WIKI_BATCH = 20             # Wikipedia API に一度に問い合わせる記事数
RUNS_KEEP = 60

NS = {
    "rss1": "http://purl.org/rss/1.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "hatena": "http://www.hatena.ne.jp/info/xmlns#",
    "ht": "https://trends.google.com/trending/rss",
}


# ── 共通 ────────────────────────────────────────────────────────

def log(*a):
    print(*a, file=sys.stderr, flush=True)


def fetch(url: str, accept: str = "*/*", retries: int = 3) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": accept, "Accept-Language": "ja,en;q=0.8"})
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
                return res.read()
        except urllib.error.HTTPError as e:
            last = e
            # 404 などは再試行しても変わらない
            if e.code not in (429, 500, 502, 503, 504):
                raise
        except Exception as e:  # noqa: BLE001 - 通信の一時的な失敗は再試行する
            last = e
        if attempt < retries:
            time.sleep(5 * (attempt + 1) ** 2)
    raise last  # type: ignore[misc]


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, obj, pretty=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        else:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)


def now_jst() -> dt.datetime:
    return dt.datetime.now(JST)


def week_id(d: dt.date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_start(wid: str) -> dt.date:
    y, w = wid.split("-W")
    return dt.date.fromisocalendar(int(y), int(w), 1)


def week_days(wid: str) -> list[str]:
    s = week_start(wid)
    return [(s + dt.timedelta(days=i)).isoformat() for i in range(7)]


def prev_week(wid: str, n: int = 1) -> str:
    return week_id(week_start(wid) - dt.timedelta(days=7 * n))


PAREN_RE = re.compile(r"[（(][^（）()]*[）)]$")


def norm(s: str) -> str:
    """表記ゆれを吸収した照合用のキー。"""
    s = unicodedata.normalize("NFKC", s).replace("_", " ").strip()
    s = PAREN_RE.sub("", s).strip()
    s = s.lower().lstrip("#＃")
    return re.sub(r"[\s・･\-‐ー−–—_/／!！?？.。、,，'’\"“”「」『』【】]", "", s)


def display_title(wiki_title: str) -> str:
    return wiki_title.replace("_", " ")


def item_id(key: str) -> str:
    return "k" + hashlib.md5(key.encode("utf-8")).hexdigest()[:10]


def snap_path(wid):
    return os.path.join(SNAP_DIR, f"{wid}.json")


def weekly_path(wid):
    return os.path.join(WEEK_DIR, f"{wid}.json")


def load_snap(wid):
    s = load_json(snap_path(wid), None) or {}
    s.setdefault("week", wid)
    s.setdefault("google", {})
    s.setdefault("wiki", {})
    s.setdefault("hatena", {})
    s.setdefault("runs", [])
    return s


# ── 収集: Googleトレンド ───────────────────────────────────────

def parse_traffic(t: str) -> int:
    t = unicodedata.normalize("NFKC", t or "").replace(",", "").replace("+", "").strip()
    m = re.match(r"([\d.]+)\s*(万|千|k|K|M)?", t)
    if not m:
        return 0
    v = float(m.group(1))
    mul = {"万": 10000, "千": 1000, "k": 1000, "K": 1000, "M": 1000000}.get(m.group(2) or "", 1)
    return int(v * mul)


def fetch_google(cfg) -> list[dict]:
    root = ET.fromstring(fetch(cfg["url"], "application/rss+xml,application/xml"))
    out = []
    for it in root.iter("item"):
        kw = (it.findtext("title") or "").strip()
        if not kw:
            continue
        traffic = (it.findtext("ht:approx_traffic", namespaces=NS) or "").strip()
        news = []
        for n in it.findall("ht:news_item", NS):
            title = html.unescape((n.findtext("ht:news_item_title", namespaces=NS) or "").strip())
            url = (n.findtext("ht:news_item_url", namespaces=NS) or "").strip()
            src = (n.findtext("ht:news_item_source", namespaces=NS) or "").strip()
            if title and url and all(x["title"] != title for x in news):
                news.append({"title": title, "url": url, "source": src})
        out.append({"kw": kw, "traffic": traffic, "n": parse_traffic(traffic), "news": news[:4]})
    return out


def merge_google(snap, items, day: str):
    for x in items:
        key = norm(x["kw"])
        if not key:
            continue
        e = snap["google"].setdefault(key, {"kw": x["kw"], "days": {}, "news": []})
        d = e["days"].setdefault(day, {"n": 0, "traffic": "", "hits": 0})
        d["hits"] += 1
        if x["n"] >= d["n"]:
            d["n"], d["traffic"] = x["n"], x["traffic"]
        for n in x["news"]:
            if all(o["url"] != n["url"] and o["title"] != n["title"] for o in e["news"]):
                e["news"].append(n)
        e["news"] = e["news"][:6]


# ── 収集: はてなブックマーク ─────────────────────────────────────

def fetch_hatena(cfg, cat) -> list[dict]:
    root = ET.fromstring(fetch(cfg["url"].format(cat=cat), "application/rss+xml,application/xml"))
    out = []
    for it in root.findall("rss1:item", NS):
        title = html.unescape((it.findtext("rss1:title", namespaces=NS) or "").strip())
        link = (it.findtext("rss1:link", namespaces=NS) or "").strip()
        if not title or not link:
            continue
        date = (it.findtext("dc:date", namespaces=NS) or "").strip()
        tags = [html.unescape(t.text or "").strip() for t in it.findall("dc:subject", NS)]
        try:
            count = int(it.findtext("hatena:bookmarkcount", namespaces=NS) or 0)
        except ValueError:
            count = 0
        out.append({"title": title, "url": link, "date": date, "count": count,
                    "tags": [t for t in tags if t and t != "あとで読む"][1:7]})
    return out


def merge_hatena(snap, cat, items, day):
    for x in items:
        e = snap["hatena"].get(x["url"])
        if e is None:
            d = day
            try:
                d = dt.datetime.fromisoformat(x["date"].replace("Z", "+00:00")).astimezone(JST).date().isoformat()
            except ValueError:
                pass
            snap["hatena"][x["url"]] = {"title": x["title"], "cat": cat, "count": x["count"],
                                        "date": d, "tags": x["tags"]}
        else:
            e["count"] = max(e["count"], x["count"])
            e["title"] = x["title"]


# ── 収集: Wikipedia ──────────────────────────────────────────

def fetch_wiki_top(cfg, day: dt.date) -> list[dict]:
    url = ("https://wikimedia.org/api/rest_v1/metrics/pageviews/top/"
           f"{cfg['project']}/all-access/{day.year}/{day.month:02d}/{day.day:02d}")
    data = json.loads(fetch(url, "application/json"))
    arts = data["items"][0]["articles"]
    stop = set(cfg.get("stoplist", []))
    prefixes = tuple(cfg.get("skip_prefixes", []))
    out = []
    for a in arts:
        t = a["article"]
        if t in stop or t.startswith(prefixes) or a["views"] < cfg.get("min_views", 0):
            continue
        out.append({"t": t, "v": a["views"]})
        if len(out) >= cfg.get("top_n", 100):
            break
    for i, x in enumerate(out):
        x["r"] = i + 1
    return out


def wiki_lookup(titles: list[str], cache: dict, offline=False) -> None:
    """Wikipedia の説明文とカテゴリを cache に入れる（キー: 問い合わせた文字列）。"""
    today = now_jst().date()
    need = []
    for t in dict.fromkeys(titles):
        c = cache.get(t)
        if c and (dt.date.fromisoformat(c["at"]) > today - dt.timedelta(days=WIKI_CACHE_DAYS)):
            continue
        need.append(t)
    if offline or not need:
        return
    for i in range(0, len(need), WIKI_BATCH):
        batch = need[i:i + WIKI_BATCH]
        q = {"action": "query", "format": "json", "formatversion": "2",
             "prop": "categories|description", "cllimit": "max", "clshow": "!hidden",
             "redirects": "1", "titles": "|".join(t.replace("_", " ") for t in batch)}
        try:
            d = json.loads(fetch("https://ja.wikipedia.org/w/api.php?" + urllib.parse.urlencode(q),
                                 "application/json"))
        except Exception as e:  # noqa: BLE001
            log(f"  wiki lookup failed: {e}")
            return
        qd = d.get("query", {})
        alias = {}
        for kind in ("normalized", "redirects"):
            for r in qd.get(kind, []):
                alias[r["from"]] = r["to"]
        pages = {p["title"]: p for p in qd.get("pages", [])}
        for t in batch:
            name = t.replace("_", " ")
            seen = set()
            while name in alias and name not in seen:
                seen.add(name)
                name = alias[name]
            p = pages.get(name)
            if not p or p.get("missing") or p.get("invalid"):
                cache[t] = {"at": today.isoformat(), "missing": True}
                continue
            cats = [c["title"].split(":", 1)[-1] for c in p.get("categories", [])]
            cache[t] = {"at": today.isoformat(), "title": p["title"],
                        "desc": p.get("description", ""), "cats": cats[:25]}
        time.sleep(1.0)


# ── ジャンル判定 ───────────────────────────────────────────────

OLD_CENTURY_RE = re.compile(r"(\d{1,2})世紀")


class Classifier:
    def __init__(self, conf):
        self.ids = [g["id"] for g in conf["genres"]]
        self.rules = {g: [re.compile(p, re.I) for p in conf["rules"].get(g, [])] for g in self.ids}
        self.url_hints = {g: [re.compile(p, re.I) for p in conf.get("url_hints", {}).get(g, [])]
                          for g in self.ids}
        self.hatena = conf.get("hatena_categories", {})
        self.overrides = {norm(k): v for k, v in conf.get("overrides", {}).items()}
        ex = conf.get("exclude", [])
        self.exclude = re.compile("|".join(ex), re.I) if ex else None

    def excluded(self, kw, wiki=None) -> bool:
        """成人向けなど、ランキングに出さない言葉。"""
        if not self.exclude:
            return False
        texts = [kw]
        if wiki and not wiki.get("missing"):
            texts += [wiki.get("desc", "")] + wiki.get("cats", [])
        return any(self.exclude.search(t or "") for t in texts)

    def _hits(self, text, w, score):
        if not text:
            return
        for g, pats in self.rules.items():
            if any(p.search(text) for p in pats):
                score[g] = score.get(g, 0) + w

    def classify(self, key, kw, wiki=None, news=(), articles=(), hatena_cat=None, tags=()):
        if key in self.overrides and self.overrides[key] in self.ids:
            return self.overrides[key], "manual"
        score: dict[str, float] = {}
        by = []
        if wiki and not wiki.get("missing"):
            before = dict(score)
            self._hits(wiki.get("desc", ""), 3, score)
            for c in wiki.get("cats", []):
                # 「16世紀日本の政治家」のような歴史上の分類で現代のジャンルに入れない
                m = OLD_CENTURY_RE.match(c)
                if m and int(m.group(1)) < 20:
                    continue
                self._hits(c, 1, score)
            if score != before:
                by.append("wikipedia")
        self._hits(kw, 2, score)
        n0 = dict(score)
        for n in news:
            self._hits(n.get("title", ""), 1, score)
            for g, pats in self.url_hints.items():
                if any(p.search(n.get("url", "")) for p in pats):
                    score[g] = score.get(g, 0) + 1
        for a in articles:
            self._hits(a.get("title", ""), 0.5, score)
        if score != n0:
            by.append("news")
        for t in tags:
            self._hits(t, 1, score)
        if hatena_cat and hatena_cat in self.hatena:
            g = self.hatena[hatena_cat]["genre"]
            score[g] = score.get(g, 0) + 1.5
            by.append("hatena")
        score.pop("other", None)
        if not score:
            return "other", "none"
        best = max(score.items(), key=lambda kv: (kv[1], -self.ids.index(kv[0])))
        if best[1] < 1:
            return "other", "none"
        return best[0], "+".join(by) or "dictionary"


# ── 集計 ─────────────────────────────────────────────────────

def google_points(n: int) -> float:
    # 100+ → 1, 1000+ → 2, 1万+ → 3, 10万+ → 4, 100万+ → 5
    return 1 + math.log10(max(n, 100) / 100)


def wiki_points(views: int, min_views: int) -> float:
    # 最低閲覧数で1、その10倍で2 ...
    return 1 + math.log10(max(views, min_views) / max(min_views, 1))


def evergreen_titles(wid, cfg) -> set[str]:
    """何週間もランキングに居続ける記事（常連）は流行ではないので除く。"""
    window = cfg.get("evergreen_window", 28)
    limit = cfg.get("evergreen_days", 20)
    end = week_start(wid) + dt.timedelta(days=6)
    start = end - dt.timedelta(days=window - 1)
    count: dict[str, int] = {}
    days = 0
    for k in range(0, window // 7 + 2):
        snap = load_json(snap_path(prev_week(wid, k)), None)
        if not snap:
            continue
        for day, arts in snap.get("wiki", {}).items():
            if start.isoformat() <= day <= end.isoformat():
                days += 1
                for a in arts:
                    count[a["t"]] = count.get(a["t"], 0) + 1
    if days < 14:  # データが少ないうちは判定しない
        return set()
    lim = limit * days / window
    return {t for t, c in count.items() if c >= lim}


def aggregate(wid: str, sources, classifier: Classifier, cache: dict, offline=False, now=None):
    now = now or now_jst()
    snap = load_snap(wid)
    days = week_days(wid)
    didx = {d: i for i, d in enumerate(days)}
    wcfg, gcfg, hcfg = sources["wiki"], sources["google"], sources["hatena"]
    ever = evergreen_titles(wid, wcfg)

    entries: dict[str, dict] = {}

    def entry(key, kw):
        return entries.setdefault(key, {
            "key": key, "kw": kw, "daily": [0.0] * 7, "sources": {}, "news": [],
            "wiki": None, "articles": [], "best": {}})

    for key, g in snap["google"].items():
        e = entry(key, g["kw"])
        e["kw"] = g["kw"]
        for day, d in g["days"].items():
            if day in didx:
                p = google_points(d["n"]) * gcfg.get("weight", 1.0)
                e["daily"][didx[day]] += p
                e["sources"]["google"] = e["sources"].get("google", 0) + 1
                if d["n"] >= e["best"].get("google_n", -1):
                    e["best"]["google_n"] = d["n"]
                    e["best"]["google"] = d["traffic"] or "—"
        e["news"] = g["news"][:4]

    for day, arts in sorted(snap["wiki"].items()):
        if day not in didx:
            continue
        for a in arts:
            if a["t"] in ever:
                continue
            key = norm(a["t"])
            if not key:
                continue
            e = entry(key, display_title(PAREN_RE.sub("", a["t"].replace("_", " ")).strip()) or a["t"])
            if e["wiki"] is None:
                e["wiki"] = a["t"]
            e["daily"][didx[day]] += wiki_points(a["v"], wcfg.get("min_views", 5000)) * wcfg.get("weight", 0.8)
            e["sources"]["wiki"] = e["sources"].get("wiki", 0) + 1
            if a["r"] < e["best"].get("wiki", 10 ** 9):
                e["best"]["wiki"] = a["r"]
                e["best"]["wiki_views"] = a["v"]

    # はてブ: 言葉がタイトルに入っている記事を関連記事にし、少し加点する
    arts = [dict(url=u, **a) for u, a in snap["hatena"].items()]
    for a in arts:
        a["_n"] = norm(a["title"])
    bonus = hcfg.get("match_bonus", 0.5) * hcfg.get("weight", 1.0)
    for e in entries.values():
        k = e["key"]
        if len(k) < 3 or (k.isascii() and len(k) < 4):
            continue
        hit = [a for a in arts if k in a["_n"]]
        if not hit:
            continue
        hit.sort(key=lambda a: -a["count"])
        e["articles"] = [{"title": a["title"], "url": a["url"], "count": a["count"]} for a in hit[:4]]
        e["sources"]["hatena"] = len(hit)
        for a in hit[:4]:
            if a["date"] in didx:
                e["daily"][didx[a["date"]]] += bonus

    keep = sources.get("keep_items", 150)
    ranked = sorted(entries.values(), key=lambda e: -sum(e["daily"]))
    # 除外で減る分を見込んで多めに候補をとり、ジャンル判定用に Wikipedia を引く
    # （Googleの言葉は記事名として試す）
    ranked = [e for e in ranked if sum(e["daily"]) > 0][:keep * 2]
    wiki_lookup([e["wiki"] or e["kw"] for e in ranked], cache, offline=offline)
    ranked = [e for e in ranked
              if not classifier.excluded(e["kw"], cache.get(e["wiki"] or e["kw"]))][:keep]

    # 過去の週次集計（推移・継続週数）
    past = []
    for k in range(1, HISTORY_WEEKS):
        w = load_json(weekly_path(prev_week(wid, k)), None)
        past.append({it["id"]: it for it in (w or {}).get("items", [])})
    prev = past[0]

    top = sum(ranked[0]["daily"]) if ranked else 1
    items = []
    for rank, e in enumerate(ranked, 1):
        iid = item_id(e["key"])
        raw = sum(e["daily"])
        score = max(1, round(raw / top * 100))
        wk = cache.get(e["wiki"] or e["kw"])
        genre, by = classifier.classify(e["key"], e["kw"], wk, e["news"], e["articles"])
        p = prev.get(iid)
        prev_score = p["score"] if p else 0
        if not p:
            status = "new"
        elif score >= prev_score * 1.5:
            status = "rising"
        elif score <= prev_score * 0.7:
            status = "falling"
        else:
            status = "steady"
        streak = (p.get("streak", 1) + 1) if p and p.get("rank", 999) <= 100 else 1
        hist = [past[k].get(iid, {}).get("score", 0) for k in range(HISTORY_WEEKS - 2, -1, -1)] + [score]
        dmax = max(e["daily"]) or 1
        wiki_page = None
        if wk and not wk.get("missing"):
            wiki_page = wk.get("title")
        items.append({
            "id": iid, "keyword": e["kw"], "genre": genre, "genre_by": by,
            "score": score, "raw": round(raw, 2), "prev_score": prev_score, "rank": rank,
            "status": status, "streak": streak,
            "daily": [round(v / dmax * 100) for v in e["daily"]],
            "history": hist,
            "sources": e["sources"], "best": {k: v for k, v in e["best"].items() if k != "google_n"},
            "desc": (wk or {}).get("desc", "") if wk else "",
            "wiki": wiki_page,
            "news": e["news"][:3], "articles": e["articles"][:3],
        })

    # はてブの話題記事（ジャンル別）
    hcats = classifier.hatena
    art_by_genre: dict[str, list] = {}
    for a in arts:
        if a["date"] not in didx:
            continue
        g, _ = classifier.classify(a["_n"], a["title"], None, (), (), hatena_cat=a["cat"], tags=a.get("tags", []))
        art_by_genre.setdefault(g, []).append(
            {"title": a["title"], "url": a["url"], "count": a["count"], "date": a["date"],
             "cat": hcats.get(a["cat"], {}).get("name", a["cat"])})
    for g in art_by_genre:
        art_by_genre[g] = sorted(art_by_genre[g], key=lambda a: -a["count"])[:10]

    end = week_start(wid) + dt.timedelta(days=7)
    # Wikipedia の日曜分が月曜のうちに届くので、確定は火曜 0:00
    finalized = now.date() >= end + dt.timedelta(days=1)
    sources_present = sorted({s for it in items for s in it["sources"]})
    genres_sum = {}
    for it in items:
        g = genres_sum.setdefault(it["genre"], {"n": 0, "vol": 0})
        g["n"] += 1
        g["vol"] += it["score"]
    out = {
        "week": wid, "range": [days[0], days[-1]], "finalized": finalized,
        "generated_at": now.isoformat(timespec="seconds"),
        "sources_present": sources_present,
        "summary": {
            "total": len(items),
            "new": sum(1 for i in items if i["status"] == "new"),
            "rising": sum(1 for i in items if i["status"] == "rising"),
            "long_running": sum(1 for i in items if i["streak"] >= 3),
        },
        "genres": genres_sum,
        "items": items,
        "articles": art_by_genre,
    }
    save_json(weekly_path(wid), out)
    log(f"  aggregated {wid}: {len(items)} items, sources={sources_present}, final={finalized}")
    return out


def update_index(run_status: dict | None, now):
    idx = load_json(INDEX_PATH, {"weeks": [], "sources": {}})
    weeks = []
    for fn in sorted(os.listdir(WEEK_DIR)):
        m = re.match(r"(\d{4}-W\d{2})\.json$", fn)
        if not m:
            continue
        w = load_json(os.path.join(WEEK_DIR, fn), {})
        weeks.append({"week": w["week"], "range": w["range"], "finalized": w["finalized"],
                      "total": w["summary"]["total"], "sources_present": w.get("sources_present", []),
                      "genres": w.get("genres", {})})
    idx["weeks"] = weeks
    if run_status:
        for k, v in run_status.items():
            old = idx["sources"].get(k, {})
            if v["ok"]:
                idx["sources"][k] = {**v, "fail_streak": 0}
            else:
                idx["sources"][k] = {**old, "ok": False, "error": v.get("error"), "tried_at": v["at"],
                                     "fail_streak": old.get("fail_streak", 0) + 1}
    idx["updated_at"] = now.isoformat(timespec="seconds")
    save_json(INDEX_PATH, idx, pretty=True)


def prune_snapshots(keep_weeks, now):
    limit = prev_week(week_id(now.date()), keep_weeks)
    for fn in os.listdir(SNAP_DIR):
        m = re.match(r"(\d{4}-W\d{2})\.json$", fn)
        if m and m.group(1) < limit:
            os.remove(os.path.join(SNAP_DIR, fn))
            log(f"  removed old snapshot {fn}")


# ── メイン ───────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill-wiki", type=int, default=0, help="Wikipediaを過去N日分さかのぼる")
    ap.add_argument("--no-fetch", action="store_true",
                    help="収集せずに、保存済みの全週を古い順に集計し直す")
    args = ap.parse_args()

    sources = load_json(os.path.join(TDIR, "sources.json"), {})
    genres = load_json(os.path.join(TDIR, "genres.json"), {})
    classifier = Classifier(genres)
    cache = load_json(CACHE_PATH, {})
    now = now_jst()
    today = now.date()
    stamp = now.isoformat(timespec="seconds")
    os.makedirs(SNAP_DIR, exist_ok=True)
    os.makedirs(WEEK_DIR, exist_ok=True)

    touched = {week_id(today), week_id(today - dt.timedelta(days=7))}
    status: dict[str, dict] = {}

    if not args.no_fetch:
        cur = load_snap(week_id(today))
        run = {"at": stamp}

        g = sources.get("google", {})
        if g.get("enabled"):
            try:
                items = fetch_google(g)
                merge_google(cur, items, today.isoformat())
                status["google"] = {"ok": True, "at": stamp, "n": len(items)}
                log(f"google: {len(items)} items")
            except Exception as e:  # noqa: BLE001
                status["google"] = {"ok": False, "at": stamp, "error": f"{type(e).__name__}: {e}"[:200]}
                log(f"google: FAILED {e}")

        h = sources.get("hatena", {})
        if h.get("enabled"):
            n, errs = 0, []
            for cat in h.get("categories", []):
                try:
                    items = fetch_hatena(h, cat)
                    merge_hatena(cur, cat, items, today.isoformat())
                    n += len(items)
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{cat}: {type(e).__name__}: {e}"[:120])
                time.sleep(1)
            status["hatena"] = ({"ok": True, "at": stamp, "n": n} if not errs or n else
                                {"ok": False, "at": stamp, "error": " / ".join(errs)[:300]})
            if errs and n:
                status["hatena"]["warning"] = " / ".join(errs)[:300]
            log(f"hatena: {n} items, errors={errs}")

        run.update({k: ("ok" if v["ok"] else "error") for k, v in status.items()})
        cur["runs"] = (cur["runs"] + [run])[-RUNS_KEEP:]
        save_json(snap_path(cur["week"]), cur)

        w = sources.get("wiki", {})
        if w.get("enabled"):
            ndays = max(args.backfill_wiki, 3)
            got, errs = 0, []
            for k in range(ndays, 0, -1):
                day = today - dt.timedelta(days=k)
                wid = week_id(day)
                snap = load_snap(wid)
                if day.isoformat() in snap["wiki"]:
                    continue
                try:
                    snap["wiki"][day.isoformat()] = fetch_wiki_top(w, day)
                    save_json(snap_path(wid), snap)
                    touched.add(wid)
                    got += 1
                except urllib.error.HTTPError as e:
                    # 前日分はまだ公開されていないことがある（次回に再試行）
                    if not (e.code == 404 and k <= 2):
                        errs.append(f"{day}: HTTP {e.code}")
                except Exception as e:  # noqa: BLE001
                    errs.append(f"{day}: {type(e).__name__}: {e}"[:120])
                time.sleep(0.5)
            # 1日でも取れていれば正常扱い（取れなかった日は次回以降に取り直す）
            status["wiki"] = ({"ok": True, "at": stamp, "n": got} if got or not errs else
                              {"ok": False, "at": stamp, "error": " / ".join(errs)[:300]})
            if errs and got:
                status["wiki"]["warning"] = " / ".join(errs)[:300]
            log(f"wiki: {got} days fetched, errors={errs}")

    if args.no_fetch:
        touched = {m.group(1) for fn in os.listdir(SNAP_DIR)
                   if (m := re.match(r"(\d{4}-W\d{2})\.json$", fn))}
    for wid in sorted(touched):
        if os.path.exists(snap_path(wid)):
            aggregate(wid, sources, classifier, cache, now=now)
            save_json(CACHE_PATH, cache)  # 途中で止まっても引いた分は残す
    save_json(CACHE_PATH, {k: v for k, v in cache.items()
                           if dt.date.fromisoformat(v["at"]) > today - dt.timedelta(days=120)})
    update_index(status or None, now)
    prune_snapshots(sources.get("keep_snapshot_weeks", 12), now)
    # 1つもソースが取れなかったときだけ失敗扱い（Actionsで気づけるように）
    if status and not any(v["ok"] for v in status.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
