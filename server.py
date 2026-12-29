#!/usr/bin/env python3
"""Serve the AI Odds Board on http://localhost:3003.

Static files come from ai-dashboard/. Extra endpoints:

- /api/valuation?slug=<event-slug> fills a gap in Polymarket's public API: the current
  private-market valuation (Nasdaq Private Market data) that Polymarket shows on "valuation
  hit" event pages. It is only embedded in the page HTML, so we fetch the page and pull it out.
- /api/image?u=<picture address> serves a card's picture from data/images/, where a background thread
  keeps a copy of each one (the originals take about two seconds each, on every visit).
- /api/kalshi returns Kalshi's open AI markets, reshaped like Polymarket events so the board
  treats both the same. Kalshi's public API doesn't allow browser requests (no CORS) and needs
  one call per series, so a background thread gathers them every 10 minutes.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from pathlib import Path as _UiPrefsPath
import ui_prefs
_UI_PREFS_PATH = _UiPrefsPath(__file__).resolve().parent / 'data/ui_prefs.json'

PORT = 3003
ROOT = Path(__file__).resolve().parent / "ai-dashboard"
CACHE_SECONDS = 15 * 60
EMPTY_SECONDS = 2 * 60      # a page without the valuation is retried sooner (Polymarket sometimes serves one)
KEEP_SECONDS = 2 * 86400    # until then, the last value found stands in for a failed or empty fetch
SAVED_FILE = Path(__file__).resolve().parent / "data" / "valuations.json"
_fetch_slots = threading.Semaphore(3)  # the page asks for every company at once; go easy on Polymarket
SLUG_RE = re.compile(r"^[a-z0-9-]{1,200}$")

_cache: dict[str, tuple[float, dict | None]] = {}
_lock = threading.Lock()
_refreshing: set[str] = set()


def fetch_valuation(slug: str) -> dict | None:
    req = urllib.request.Request(
        f"https://polymarket.com/event/{slug}",
        headers={"User-Agent": "Mozilla/5.0 (ai-odds-board local dashboard)"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
    # The data sits in the Next.js payload as escaped JSON: {\"isHitMarket\":true,...}
    text = html.replace('\\"', '"')
    start = text.find('{"isHitMarket":')
    if start == -1:
        return None
    obj, _ = json.JSONDecoder().raw_decode(text, start)
    if not obj.get("currentValuation"):
        return None
    history = [[p["time"], p["close"]] for p in obj.get("data", []) if p.get("close")]
    return {
        "company": obj.get("companyName"),
        "current": obj["currentValuation"],
        "history": history,
        "source": obj.get("sourceUrl"),
        "asOf": obj.get("endDate"),
    }


def _saved() -> dict:
    try:
        return json.loads(SAVED_FILE.read_text())
    except (OSError, ValueError):
        return {}


def get_valuation(slug: str) -> dict | None:
    now = time.time()
    with _lock:
        hit = _cache.get(slug)
        if hit and now - hit[0] < (CACHE_SECONDS if hit[1] else EMPTY_SECONDS):
            return hit[1]
        # Out of date: answer with the last value (or none yet) at once and look for a new one behind the
        # scenes; the page asks again every minute. Browsers hold pictures back while a slow request is open.
        if slug not in _refreshing:
            _refreshing.add(slug)
            threading.Thread(target=refresh_valuation, args=(slug,), daemon=True).start()
        last = _saved().get(slug)
        return last["value"] if last and now - last["at"] < KEEP_SECONDS else None


def refresh_valuation(slug: str) -> None:
    now = time.time()
    try:
        with _fetch_slots:
            value = fetch_valuation(slug)
    except Exception as e:  # network or parse failure: fall back to the last value found
        print(f"valuation fetch failed for {slug}: {e}", flush=True)
        value = None
    with _lock:
        saved = _saved()
        if value:
            saved[slug] = {"at": now, "value": value}
            SAVED_FILE.parent.mkdir(exist_ok=True)
            SAVED_FILE.write_text(json.dumps(saved))
        elif slug in saved and now - saved[slug]["at"] < KEEP_SECONDS:
            value = saved[slug]["value"]
        _cache[slug] = (now, value)
        _refreshing.discard(slug)


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        # Make browsers revalidate the page, so an update shows on the next load.
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_POST(self):
        if ui_prefs.handle_post(self, _UI_PREFS_PATH):
            return
        self.send_error(404)

    def do_GET(self):
        if ui_prefs.handle_get(self, _UI_PREFS_PATH):
            return
        url = urllib.parse.urlparse(self.path)
        if url.path in ("/api/kalshi", "/api/polymarket"):
            with _lock:
                body = json.dumps(_kalshi if url.path == "/api/kalshi" else _poly).encode()
            if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                body = gzip.compress(body, 5)
                gzipped = True
            else:
                gzipped = False
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            return self.wfile.write(body)
        if url.path == "/api/image":
            return self.send_picture(urllib.parse.parse_qs(url.query).get("u", [""])[0])
        if url.path != "/api/valuation":
            return super().do_GET()
        slug = urllib.parse.parse_qs(url.query).get("slug", [""])[0]
        if not SLUG_RE.match(slug):
            return self.send_error(400, "bad slug")
        body = json.dumps(get_valuation(slug)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_picture(self, address: str):
        if not allowed_picture(address):
            return self.send_error(400, "not a card picture")
        try:
            body = picture_file(address).read_bytes()
        except OSError:
            # Not copied yet: the browser gets the original, so a slow one never holds up the page.
            self.send_response(302)
            self.send_header("Location", address)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        self.send_response(200)
        self.send_header("Content-Type", picture_type(body) or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=2592000, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


# ---------- Card pictures, copied once each ----------
PICTURES = Path(__file__).resolve().parent / "data" / "images"
PICTURE_HOSTS = {"polymarket-upload.s3.us-east-2.amazonaws.com", "kalshi-public-docs.s3.amazonaws.com"}
PICTURE_MAX = 8 * 1024 * 1024
PICTURE_BIG = 60 * 1024
PICTURE_RETRY = 86400       # a picture that doesn't exist is asked for again a day later
PICTURE_KEEP = 60 * 86400   # copies of pictures no card uses any more are deleted after this
_missing: dict[str, float] = {}


def allowed_picture(address: str) -> bool:
    url = urllib.parse.urlparse(address)
    return url.scheme == "https" and url.netloc in PICTURE_HOSTS


def picture_file(address: str) -> Path:
    return PICTURES / hashlib.sha256(address.encode()).hexdigest()[:40]


def picture_type(body: bytes) -> str | None:
    for start, kind in ((b"\xff\xd8", "image/jpeg"), (b"\x89PNG", "image/png"), (b"GIF8", "image/gif")):
        if body.startswith(start):
            return kind
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    return "image/avif" if body[4:12] == b"ftypavif" else None


def copy_picture(address: str) -> None:
    try:
        # Addresses can hold spaces or accents, which a request has to spell out.
        req = urllib.request.Request(urllib.parse.quote(address, safe=":/?&=%+"), headers={"User-Agent": "ai-odds-board/1.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read(PICTURE_MAX + 1)
        if len(body) > PICTURE_MAX or not picture_type(body):
            raise ValueError("not a usable picture")
        PICTURES.mkdir(parents=True, exist_ok=True)
        file = picture_file(address)
        tmp = file.with_suffix(".tmp")
        tmp.write_bytes(body)
        if len(body) > PICTURE_BIG:  # shown at 32 pixels, yet some are megabytes; macOS's own tool shrinks them
            subprocess.run(["/usr/bin/sips", "-Z", "128", str(tmp)], capture_output=True, timeout=30)
            if not picture_type(tmp.read_bytes()):
                tmp.write_bytes(body)
        tmp.replace(file)
    except urllib.error.HTTPError as e:
        _missing[address] = time.time() if e.code in (403, 404) else time.time() - PICTURE_RETRY + 600
    except (OSError, ValueError, subprocess.SubprocessError):
        _missing[address] = time.time() - PICTURE_RETRY + 600  # dropped connection or odd file: ten minutes


def pictures_loop() -> None:
    while True:
        with _lock:
            events = list(_poly["events"].values()) + list(_kalshi["events"])
        wanted = {a for a in (e.get("icon") or e.get("image") for e in events) if a and allowed_picture(a)}
        now = time.time()
        todo = [a for a in wanted if not picture_file(a).exists() and now - _missing.get(a, 0) > PICTURE_RETRY]
        with ThreadPoolExecutor(3) as pool:
            list(pool.map(copy_picture, todo))
        if todo:
            print(f"Pictures: copied {sum(picture_file(a).exists() for a in todo)} of {len(todo)}", flush=True)
        if wanted:
            used = {picture_file(a).name for a in wanted}
            for file in PICTURES.glob("*"):
                if file.name not in used and now - file.stat().st_mtime > PICTURE_KEEP:
                    file.unlink(missing_ok=True)
        time.sleep(60)


KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2"
KALSHI_REFRESH = 10 * 60
KALSHI_PAUSE = 0.3  # between requests; Kalshi rate-limits bursts
KALSHI_CATEGORIES = ["Science and Technology", "Companies", "Financials", "Economics", "Politics"]
# A series counts as AI if its title mentions one of these (Kalshi has no AI category to speak of).
KALSHI_AI = re.compile(r"\b(ai|a\.i\.|agi|openai|anthropic|claude|fable|chatgpt|gpt|gemini|deepmind|grok|xai|llama|"
                       r"deepseek|qwen|mistral|kimi|llms?|artificial intelligence|superintelligence|nvidia|"
                       r"data centers?|humanoid|robotaxi|waymo|optimus|perplexity|cursor|anysphere|mythos|astra)\b", re.I)
_kalshi = {"events": [], "updated": None, "error": None}
# The last good Kalshi list, kept on disk so a restart serves it while the slow refresh runs.
KALSHI_CACHE = Path(__file__).resolve().parent / "data" / "kalshi.json"


def load_kalshi_cache() -> None:
    try:
        cached = json.loads(KALSHI_CACHE.read_text())
        _kalshi.update(events=cached["events"], updated=cached["updated"], error=None)
    except (OSError, ValueError, KeyError):
        pass


def kalshi_get(path: str):
    """GET with retries for rate limits (429) and dropped connections."""
    for attempt in range(5):
        req = urllib.request.Request(KALSHI_API + path, headers={"Accept": "application/json", "User-Agent": "ai-odds-board/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Kalshi request kept failing: {path}")


def kalshi_price(m: dict) -> float | None:
    """Yes probability: the bid/ask midpoint when the book is tight, else the last trade."""
    num = lambda k: float(m.get(k) or 0)
    bid, ask, last = num("yes_bid_dollars"), num("yes_ask_dollars"), num("last_price_dollars")
    if 0 < ask and ask - bid <= 0.2:
        return (bid + ask) / 2
    return last if last > 0 else None


KALSHI_SCALE = {"thousand": "K", "million": "M", "billion": "B", "trillion": "T"}


def kalshi_threshold(label: str) -> str | None:
    """Kalshi's threshold ladders ("Above 25.1%", "At least 1550 score", "Above $77.5B",
    "Above 150 million gallons") in the page's threshold style ("25.1%+", "1550+", "$77.5B+",
    "150M+"), so it estimates the likely value instead of counting the rungs as separate events.
    "Below X" becomes "↓X" (a chance the value is at most X)."""
    m = re.match(r"^(above|over|at least|more than|below|under|less than)\s+(\$?[\d,.]+)\s*(%|[kmbt]\b|thousand|million|billion|trillion)?", label.strip(), re.I)
    if not m:
        return None
    word, number, unit = m.group(1).lower(), m.group(2).replace(",", ""), (m.group(3) or "")
    unit = KALSHI_SCALE.get(unit.lower(), unit.upper() if unit != "%" else "%")
    return f"↓{number}{unit}" if word in ("below", "under", "less than") else f"{number}{unit}+"


def kalshi_label(label: str) -> str:
    """Kalshi words date ladders as "Before Feb 1, 2027" / "Before 2030"; the page reads Polymarket's
    "by" style, so give the last day that counts instead ("Jan 31, 2027", "Dec 31, 2029").
    Threshold ladders are converted by kalshi_threshold."""
    from datetime import datetime, timedelta
    threshold = kalshi_threshold(label)
    if threshold:
        return threshold
    m = re.match(r"^before\s+(.+)$", label.strip(), re.I)
    if not m:
        return label
    rest = m.group(1).strip()
    if re.fullmatch(r"\d{4}", rest):
        return f"Dec 31, {int(rest) - 1}"
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            day = datetime.strptime(rest, fmt) - timedelta(days=1)
            return f"{day:%b} {day.day}, {day.year}"
        except ValueError:
            pass
    # "Before March, 2027" / "Before November": the last day of the month before. Without a
    # year, it's the next time that month starts.
    month = re.fullmatch(r"([A-Za-z]+),?\s*(\d{4})?", rest)
    if month:
        for fmt in ("%B", "%b"):
            try:
                number = datetime.strptime(month.group(1), fmt).month
            except ValueError:
                continue
            today = datetime.now()
            year = int(month.group(2)) if month.group(2) else today.year + (number <= today.month)
            day = datetime(year, number, 1) - timedelta(days=1)
            return f"{day:%b} {day.day}, {day.year}"
    return label


def kalshi_event(e: dict) -> dict | None:
    """A Kalshi event in the shape of a Polymarket gamma event (what the page's prepare() reads)."""
    markets = []
    for m in e.get("markets", []):
        p = kalshi_price(m)
        if p is None or m.get("status") not in ("active", "open"):
            continue
        contracts = float(m.get("volume_fp") or 0)
        prev = float(m.get("previous_price_dollars") or 0)
        markets.append({
            "question": m.get("title") or e["title"],
            "groupItemTitle": kalshi_label(m.get("yes_sub_title") or m.get("subtitle") or m.get("title") or ""),
            "outcomes": '["Yes","No"]',
            "outcomePrices": json.dumps([str(p), str(1 - p)]),
            "oneDayPriceChange": p - prev if prev > 0 else 0,
            # Kalshi counts contracts ($1 payout each); contracts × price approximates dollars traded.
            "volume": contracts * p,
            "volume24h": float(m.get("volume_24h_fp") or 0) * p,
            "endDate": m.get("close_time"),
            "active": True,
            "closed": False,
        })
    if not markets:
        return None
    series = e["series_ticker"]
    return {
        "id": f"kalshi:{e['event_ticker']}",
        "title": e["title"],
        "slug": e["event_ticker"].lower(),
        "url": f"https://kalshi.com/markets/{series.lower()}",
        "source": "kalshi",
        # Kalshi keeps a picture per series here (not in the API); the page hides it if missing.
        "image": f"https://kalshi-public-docs.s3.amazonaws.com/series-images-webp/{series.upper()}.webp",
        "volume": sum(m["volume"] for m in markets),
        "volume24hr": sum(m["volume24h"] for m in markets),
        "endDate": e.get("strike_date") or max((m["endDate"] for m in markets if m["endDate"]), default=None),
        "negRisk": bool(e.get("mutually_exclusive")),
        "markets": markets,
    }


def refresh_kalshi() -> None:
    series = []
    for category in KALSHI_CATEGORIES:
        series += kalshi_get("/series?category=" + urllib.parse.quote(category)).get("series") or []
        time.sleep(KALSHI_PAUSE)
    tickers = sorted({x["ticker"] for x in series if KALSHI_AI.search(x.get("title") or "")})
    events = []
    failed = 0
    for ticker in tickers:
        try:
            page = kalshi_get(f"/events?series_ticker={ticker}&status=open&with_nested_markets=true&limit=100")
        except Exception:  # one bad series shouldn't sink the rest
            failed += 1
            continue
        events += [ev for ev in (kalshi_event(e) for e in page.get("events", [])) if ev]
        time.sleep(KALSHI_PAUSE)
    if failed > len(tickers) // 2:
        raise RuntimeError(f"{failed} of {len(tickers)} Kalshi series failed")
    with _lock:
        _kalshi.update(events=events, updated=time.time(), error=None)
    KALSHI_CACHE.parent.mkdir(exist_ok=True)
    tmp = KALSHI_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"events": events, "updated": _kalshi["updated"]}))
    tmp.replace(KALSHI_CACHE)
    print(f"Kalshi: {len(events)} open AI events from {len(tickers)} series", flush=True)


# ---------- Polymarket: fetched here on a schedule so the page loads at once ----------
# The page used to ask Gamma for ~40 tag and search lists itself on every visit and every minute;
# once Gamma slowed down that took minutes. Now one background loop fetches them (4 at a time),
# keeps the last good copy on disk, and the page reads it from /api/polymarket.
GAMMA_API = "https://gamma-api.polymarket.com"
POLY_REFRESH = 60          # seconds between the end of one refresh and the start of the next
POLY_WORKERS = 4
# Tags that are AI by definition: every active event in them is kept.
AI_TAGS = ["ai", "openai", "anthropic", "claude", "xai", "chatgpt", "deepseek", "grok", "llm", "ai-regulation",
           "ai-safety", "compute", "artificial-intelligence", "humanoid", "robot", "optimus", "self-driving", "sam-altman"]
# Broad tags with some AI events: the page keeps only events whose title looks AI-related.
BROAD_TAGS = ["gemini", "google", "nvidia", "tech", "big-tech", "business", "ipos", "privates", "elon-musk"]
# Free-text searches catch AI bets filed under unrelated tags (e.g. an AI executive order under politics).
SEARCHES = ["AI", "artificial intelligence", "AGI", "superintelligence", "data center", "humanoid robot", "LLM",
            "AI executive order", "AI bill", "AI regulation", "AI chips", "AI model"]
# Policy bets that may not mention AI (US-China deals, export controls, tariffs), for the Policy & laws tab;
# the page keeps only those that look like law or policy and touch China, chips or tech.
POLICY_SEARCHES = ["US China", "China tariff", "export controls", "chip export", "data center moratorium", "AI law"]
# Tech bets (not AI) for the Tech tab, kept by the page when the title names a tech company or deal.
TECH_TAGS = ["spacex", "tesla", "apple", "microsoft", "amazon", "meta", "acquisitions", "market-cap"]
EVENT_FIELDS = ("id", "title", "slug", "volume", "volume24hr", "endDate", "icon", "image", "negRisk", "closed", "active")
MARKET_FIELDS = ("id", "slug", "question", "groupItemTitle", "outcomes", "outcomePrices", "oneDayPriceChange",
                 "volume", "endDate", "active", "closed")
POLY_CACHE = Path(__file__).resolve().parent / "data" / "polymarket.json"
_poly = {"events": {}, "groups": {"ai": [], "broad": [], "search": [], "tech": [], "policy": []}, "updated": None, "error": None}
_poly_lists: dict[str, list] = {}   # last good event list per tag or search, reused when one fetch fails


def gamma_get(path: str):
    for attempt in range(4):
        req = urllib.request.Request(GAMMA_API + path, headers={
            "Accept": "application/json", "Accept-Encoding": "gzip", "User-Agent": "ai-odds-board/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw)
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"Polymarket request kept failing: {path}")


def trim_event(e: dict) -> dict:
    out = {k: e[k] for k in EVENT_FIELDS if k in e}
    out["markets"] = [{k: m[k] for k in MARKET_FIELDS if k in m} for m in e.get("markets") or []]
    return out


def fetch_tag(tag: str) -> list:
    out = []
    for offset in range(0, 1000, 100):
        page = gamma_get(f"/events?tag_slug={urllib.parse.quote(tag)}&active=true&closed=false&limit=100&offset={offset}")
        out += page
        if len(page) < 100:
            break
    return out


def fetch_search(q: str) -> list:
    return gamma_get(f"/public-search?q={urllib.parse.quote(q)}&limit_per_type=50&events_status=active").get("events") or []


def load_poly_cache() -> None:
    try:
        cached = json.loads(POLY_CACHE.read_text())
        _poly.update(events=cached["events"], groups=cached["groups"], updated=cached["updated"], error=None)
    except (OSError, ValueError, KeyError):
        pass


def refresh_polymarket() -> None:
    jobs = [("ai", "tag", t) for t in AI_TAGS] + [("broad", "tag", t) for t in BROAD_TAGS] \
        + [("search", "search", q) for q in SEARCHES] + [("tech", "tag", t) for t in TECH_TAGS] \
        + [("policy", "search", q) for q in POLICY_SEARCHES]

    def run(job):
        _, kind, name = job
        key = f"{kind}:{name}"
        try:
            events = fetch_tag(name) if kind == "tag" else fetch_search(name)
            _poly_lists[key] = [trim_event(e) for e in events]
            return True
        except Exception as e:  # one bad list shouldn't sink the rest; its last good copy stands in
            print(f"Polymarket {key} failed: {e}", flush=True)
            return False

    with ThreadPoolExecutor(POLY_WORKERS) as pool:
        ok = list(pool.map(run, jobs))
    if ok.count(False) > len(jobs) // 2:
        raise RuntimeError(f"{ok.count(False)} of {len(jobs)} Polymarket lists failed")
    events, groups = {}, {"ai": [], "broad": [], "search": [], "tech": [], "policy": []}
    for group, kind, name in jobs:
        for e in _poly_lists.get(f"{kind}:{name}", []):
            events.setdefault(str(e["id"]), e)
            groups[group].append(str(e["id"]))
    with _lock:
        _poly.update(events=events, groups=groups, updated=time.time(), error=None)
    POLY_CACHE.parent.mkdir(exist_ok=True)
    tmp = POLY_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"events": events, "groups": groups, "updated": _poly["updated"]}))
    tmp.replace(POLY_CACHE)


def polymarket_loop() -> None:
    while True:
        started = time.time()
        try:
            refresh_polymarket()
            print(f"Polymarket: {len(_poly['events'])} events in {time.time() - started:.0f}s", flush=True)
        except Exception as e:  # keep serving the last good copy
            with _lock:
                _poly["error"] = str(e)
            print(f"Polymarket refresh failed: {e}", flush=True)
        time.sleep(POLY_REFRESH)


def kalshi_loop() -> None:
    while True:
        try:
            refresh_kalshi()
            wait = KALSHI_REFRESH
        except Exception as e:  # keep serving the last good list, and try again soon
            with _lock:
                _kalshi["error"] = str(e)
            print(f"Kalshi refresh failed: {e}", flush=True)
            wait = 60
        time.sleep(wait)


if __name__ == "__main__":
    load_kalshi_cache()
    load_poly_cache()
    threading.Thread(target=kalshi_loop, daemon=True).start()
    threading.Thread(target=polymarket_loop, daemon=True).start()
    threading.Thread(target=pictures_loop, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", PORT), partial(Handler, directory=str(ROOT)))
    print(f"AI Odds Board on http://localhost:{PORT}")
    server.serve_forever()
