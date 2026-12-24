#!/usr/bin/env python3
"""
Poly Desk - Signal Lab (v1)

Watches every open Polymarket US market, logs trading "signals" when
something interesting happens, and then scores each signal later:
would following it (or fading it) have made money after fees?

It NEVER places trades. It only reads public market data.

Commands:
    python3 lab.py check   -> fetch one page of markets and print what it sees
    python3 lab.py run     -> run the lab + dashboard forever (the server does this)

Only the Python standard library is used, so nothing needs to be installed.
"""

import base64
import hashlib
import hmac
import html
import json
import re
import logging
import os
import sqlite3
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
try:
    import sources
except ImportError:  # sources.py missing: run without other exchanges
    sources = None
import paper
import tags
import alerts
import check
HORIZONS = [5, 60, 1440]  # minutes after a signal at which we check the price

DEFAULT_CONFIG = {
    "api_base": "https://gateway.polymarket.us",
    "poll_seconds": 60,              # how often to scan all markets
    "page_size": 200,                # markets per API request
    "max_requests_per_second": 10,   # public limit is 20/second per server
    "move_window_minutes": 10,       # line-move lookback window
    "move_threshold_cents": 5,       # a move this big inside the window = signal
    "min_volume": 1000,              # ignore markets with less lifetime volume
    "max_spread_cents": 10,          # ignore markets with a wider bid/ask spread
    "min_price": 0.05,               # ignore penny markets below 5c or above 95c
    "volume_spike_multiple": 8,      # volume jump vs. that market's usual jump
    "volume_spike_min": 5000,        # ...and at least this much volume in one scan
    "on_volume_min": 2000,           # a line move with this much volume = "on volume"
    "sum_gap_cents": 3,              # multi-outcome prices off from $1 by this much
    "events_every_minutes": 15,      # how often to run the multi-outcome check
    "fee_coefficient": 0.06,         # fallback only (Polymarket US schedule); each market's own number wins
    "signal_cooldown_minutes": 60,   # one signal per market per type per hour
    "settle_check_minutes": 30,      # how often to look up results for closed markets
    "use_kalshi": True,              # compare prices with Kalshi
    "use_polymarket": True,          # compare prices with the main Polymarket exchange
    "gap_cents": 5,                  # other exchange disagrees by this much = signal
    "cross_refresh_minutes": 30,     # how often to re-read the other exchanges (heavy: ~55k Kalshi markets)
    "match_min_score": 0.75,
    "paper_start_cash": 1500,        # pretend wallet starting balance
    "paper_stake": 10,               # pretend dollars per trade (small bets = more bets per $375 wallet)
    "paper_max_open_per_bot": 37,    # most trades one bot can have open at once ($375 / $10)
    "paper_max_per_game": 2,         # most open trades one bot can have on the same game/event
    "paper_max_toll_cents": 1,       # bots only bet when the buy/sell gap is this small
    "paper_skip_live": True,         # bots skip games that are being played right now
    "paper_min_hours_left": 12,      # jump/gap bots skip markets ending sooner than this (usually live)
    "paper_stale_hours": 4,          # a finished market with no result yet: sell at last price after this
    "paper_favorites_wait_hours": 48,  # ...but Favorites waits this long for the real result
    "paper_max_slippage": 0.02,      # bots won't pay more than 2c above the best price on the order book
    "paper_min_fill": 0.5,           # skip if less than half the bet size is really for sale near the best price
    "paper_max_real_toll_cents": 3,  # skip if real buyers would pay us back more than 3c less than we paid
    "flip_min_move_cents": 5,        # Flippers: a move this big (in 10 min) starts a flip
    "flip_target_cents": 3,          # Flippers: sell when up this much
    "flip_stop_cents": 4,            # Flippers: sell when down this much
    "flip_hold_minutes": 120,        # Flippers: sell after this long no matter what
    "flip_max_toll_cents": 2,        # Flippers: real buyers must be within 2c of what we paid
    "flip_min_traded": 2000,         # Flippers: market must have traded at least this many contracts ever
    "closed_after_missing_minutes": 20,  # a market missing from scans this long is treated as closed          # how similar two questions must be to count as the same
    "dashboard_port": 8080,
    "dashboard_user": "admin",
    "dashboard_password": "",
    "db_path": "lab.db",
}

log = logging.getLogger("polydesk")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    for name in ("config.json", "config.local.json"):
        path = os.path.join(HERE, name)
        if os.path.exists(path):
            with open(path) as f:
                cfg.update(json.load(f))
    if not os.path.isabs(cfg["db_path"]):
        cfg["db_path"] = os.path.join(HERE, cfg["db_path"])
    return cfg


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def now_ts():
    return time.time()


def iso(ts):
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def to_price(x):
    """Turn an API amount ({"value": "0.55"} or "0.55" or 55) into dollars 0..1."""
    if isinstance(x, dict):
        x = x.get("value")
    if x is None or x == "":
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v > 1.5:  # looks like cents
        v = v / 100.0
    return v


def to_num(x):
    if isinstance(x, dict):
        x = x.get("value")
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def fee(price, coef):
    """Taker fee per contract (dollars) at a given price."""
    if price is None:
        return 0.0
    return coef * price * (1.0 - price)


def find_list(obj, key):
    """First list stored under `key` anywhere in a JSON blob."""
    if isinstance(obj, dict):
        if isinstance(obj.get(key), list):
            return obj[key]
        for v in obj.values():
            r = find_list(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_list(v, key)
            if r is not None:
                return r
    return None


def find_key(obj, key):
    """First value stored under `key` anywhere in a JSON blob."""
    if isinstance(obj, dict):
        if key in obj and not isinstance(obj[key], (dict, list)):
            return obj[key]
        for v in obj.values():
            r = find_key(v, key)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, key)
            if r is not None:
                return r
    return None


def find_price(obj, keys=("settlement", "settlementPx", "px", "priceC", "price", "settlementPrice")):
    """Search a JSON blob for the first settlement-looking price."""
    if isinstance(obj, dict):
        for k in keys:
            for actual in obj:
                if actual.lower() == k.lower():
                    v = obj[actual]
                    if actual.lower() == "pricec":
                        n = to_num(v)
                        if n is not None:
                            return n / 100.0
                    p = to_price(v)
                    if p is not None:
                        return p
        for v in obj.values():
            p = find_price(v, keys)
            if p is not None:
                return p
    elif isinstance(obj, list):
        for v in obj:
            p = find_price(v, keys)
            if p is not None:
                return p
    return None


# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #

class Api:
    def __init__(self, cfg):
        self.base = cfg["api_base"].rstrip("/")
        self.min_gap = 1.0 / max(0.1, cfg["max_requests_per_second"])
        self._last = 0.0
        self.requests = 0
        self.errors = 0

    def get(self, path, params=None):
        wait = self.min_gap - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        req = urllib.request.Request(url, headers={
            "Accept": "application/json",
            "User-Agent": "polydesk-signal-lab/1.0",
        })
        for attempt in range(3):
            self._last = time.time()
            self.requests += 1
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                self.errors += 1
                if e.code == 429 or e.code >= 500:
                    time.sleep(2 * (attempt + 1))
                    continue
                if e.code == 404:
                    return None
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                self.errors += 1
                time.sleep(2 * (attempt + 1))
        raise RuntimeError("API unreachable: " + url)

    def all_open_markets(self, page_size, progress=None, parse=None):
        """
        Page through every open market. If `parse` is given, each market is
        shrunk to the few fields we need right away, so memory stays small
        (the full market objects are large). Returns (markets, raw_count).
        """
        out, offset, seen, raw_count = [], 0, set(), 0
        for page in range(400):  # safety cap
            data = self.get("/v1/markets", {
                "active": "true", "closed": "false",
                "limit": page_size, "offset": offset,
            })
            batch = (data or {}).get("markets") or []
            data = None
            n_batch, n_new = len(batch), 0
            for m in batch:
                slug = m.get("slug")
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                n_new += 1
                raw_count += 1
                if parse:
                    p = parse(m)
                    if p:
                        out.append(p)
                else:
                    out.append(m)
            batch = None
            if n_batch and not n_new:
                log.info("market list repeated itself at offset %d - stopping there", offset)
                break
            if progress and page % 5 == 0:
                progress(raw_count)
            if not n_batch:
                break
            offset += n_batch  # the server may cap page size below what we asked for
        return out, raw_count

    def open_events(self, page_size):
        """Every open event. Keeps only what we need from each, to save memory."""
        out, offset, seen = [], 0, set()
        for _ in range(400):
            try:
                data = self.get("/v1/events", {
                    "active": "true", "closed": "false",
                    "limit": page_size, "offset": offset,
                })
            except Exception as e:
                log.warning("events paging stopped at offset %d: %s", offset, e)
                break
            batch = data if isinstance(data, list) else (data or {}).get("events") or []
            if not batch:
                break
            fresh = 0
            for ev in batch:
                key = ev.get("slug") or ev.get("id")
                if key in seen:
                    continue
                seen.add(key)
                fresh += 1
                out.append({"slug": ev.get("slug"), "title": ev.get("title"),
                            "markets": [{"slug": m.get("slug")} for m in (ev.get("markets") or [])
                                        if isinstance(m, dict)]})
            if not fresh:
                break
            offset += len(batch)  # the server may cap page size below what we asked for
        return out

    def settlement(self, slug):
        return self.get("/v1/markets/%s/settlement" % urllib.parse.quote(slug))

    def market(self, slug):
        return self.get("/v1/market/slug/%s" % urllib.parse.quote(slug))

    def book(self, slug):
        return self.get("/v1/markets/%s/book" % urllib.parse.quote(slug))


RECORD_RE = __import__("re").compile(r"^\d+(-\d+){1,2}$")  # team records like 10-2-2


def _subject_name(m):
    subj = m.get("subject")
    if isinstance(subj, dict):
        for k in ("displayName", "name"):
            if subj.get(k):
                return str(subj[k]).strip()
    for side in m.get("marketSides") or []:
        if isinstance(side, dict) and side.get("long"):
            team = side.get("team")
            if isinstance(team, dict) and team.get("name"):
                return str(team["name"]).strip()
            if side.get("description"):
                d = str(side["description"]).strip()
                if d.lower() not in ("yes", "no", "long", "short"):
                    return d
    return ""


# Table tennis: Polymarket titles are just two player names, so look at the market code and its other text.
TT_WORDS = re.compile(r"table.?tennis|ping.?pong|\bittf\b|\bwtt\b|setka|tt elite|tt cup|tt star|liga pro", re.I)
TT_SLUG = re.compile(r"^(?:[a-z]{2,6}-)?(?:tt|wtt|ittf|setka|tabletennis|ligapro)[a-z0-9]*-")


def is_table_tennis(slug, m):
    if TT_SLUG.match(slug or ""):
        return True
    bits = " ".join(str(v) for k, v in m.items() if isinstance(v, str) and k not in ("id", "slug") and len(v) < 2000)
    return bool(TT_WORDS.search(bits))


SPORT_PREFIX = re.compile(r"^(nba|wnba|nfl|nhl|mlb|cfb|cbb|ncaab|ncaaf|wcbb|mls|epl|ufc|atp|wta|soccer|tennis|golf)-")


def event_link(ev_slug):
    """Game pages live at polymarket.us/sports/<league>/<event>, everything else at /event/<event>."""
    ev = (ev_slug or "").replace("polymarket-us-", "")
    m = SPORT_PREFIX.match(ev)
    if m:
        return "https://polymarket.us/sports/%s/%s" % (m.group(1), ev)
    return "https://polymarket.us/event/%s" % ev


PERIODS = [("1st quarter", r"1st quarter|first quarter|\bq1\b|-1q-|-q1-"),
           ("2nd quarter", r"2nd quarter|second quarter|\bq2\b|-2q-|-q2-"),
           ("3rd quarter", r"3rd quarter|third quarter|\bq3\b|-3q-|-q3-"),
           ("4th quarter", r"4th quarter|fourth quarter|\bq4\b|-4q-|-q4-"),
           ("1st half", r"1st half|first half|-1h-|-h1-|\b1h\b"),
           ("2nd half", r"2nd half|second half|-2h-|-h2-|\b2h\b"),
           ("1st period", r"1st period|first period|-1p-|-p1-"),
           ("2nd period", r"2nd period|second period|-2p-|-p2-"),
           ("3rd period", r"3rd period|third period|-3p-|-p3-")]


def period_of(m):
    """Totals / spreads for part of a game look the same as full-game ones in the title.
    Find which part from the market's other fields. Only answer when exactly one part is named."""
    bits = " ".join(str(m.get(k) or "") for k in ("slug", "subtitle", "sportsMarketType", "marketType",
                                                   "period", "titleShort", "groupItemTitle", "description"))
    low = "-" + bits.lower().replace(" ", " ") + "-"
    hits = [name for name, pat in PERIODS if re.search(pat, low)]
    return hits[0] if len(hits) == 1 else None


VS_RE = re.compile(r"([A-Za-z0-9.'&() ]{2,40}?)\s+vs\.?\s+([A-Za-z0-9.'&() ]{2,40}?)(?=\?|\s+-|\s+scheduled|\s+be\s|$)", re.I)


def matchup_key(title):
    """'Will Zion ... in LA Lakers vs. NO Pelicans?' and 'LA Lakers vs. NO Pelicans - Who will win' -> same key."""
    t = re.sub(r"who will win in the upcoming [a-z ]*?event\s*", "", title or "", flags=re.I)
    if t.lower().startswith("will ") and " in " in t.lower():   # props / spreads / totals: game after " in "
        tail = t[t.lower().rfind(" in ") + 4:]
        m = VS_RE.search(tail)
    else:
        m = None
    m = m or VS_RE.search(t)
    if not m:
        return None
    clean = lambda x: re.sub(r"[^a-z0-9]+", " ", re.sub(r"^(the|will the)\s+", "",
                                                       re.sub(r"\(.*?\)", "", x).strip().lower())).strip()
    a, b = clean(m.group(1)), clean(m.group(2))
    if not a or not b:
        return None
    return "game:" + " | ".join(sorted([a, b]))


def parse_market(m):
    """Pull the fields we need out of one market object. Returns None if unusable."""
    slug = m.get("slug")
    if not slug:
        return None
    bid = to_price(m.get("bestBidQuote"))
    ask = to_price(m.get("bestAskQuote"))
    if bid is None or ask is None or bid <= 0 or ask >= 1 or ask < bid:
        return None
    question = (m.get("question") or "").strip()
    short = (m.get("title") or "").strip()
    title = question or short or slug
    if short and short.lower() not in title.lower():
        title = "%s - %s" % (title, short)  # e.g. "Pro Football MVP - Trevor Lawrence"
    sub = (m.get("subtitle") or "").strip()
    if sub and sub not in title and not RECORD_RE.match(sub):
        title = "%s - %s" % (title, sub)
    # Who/what this market is about (team or player), which Polymarket US
    # sometimes keeps outside the title - e.g. "MLS Champion" + "Inter Miami"
    who = _subject_name(m)
    if who and who.lower() not in title.lower():
        title = "%s - %s" % (title, who)
    if sub and RECORD_RE.match(sub) and not who:
        title = "%s (%s)" % (title, sub)  # no name found: keep the record so markets stay distinguishable
    if re.search(r"\btotal in |\bcover\b|\bspread\b", title, re.I):
        per = period_of(m)
        if per and per not in title.lower():
            title = "%s (%s)" % (title, per)
    return {
        "tt": is_table_tennis(slug, m),
        "slug": slug,
        "title": title,
        "category": (m.get("category") or "other"),
        "bid": bid,
        "ask": ask,
        "mid": (bid + ask) / 2.0,
        "volume": to_num(m.get("volume")) or 0.0,
        "end": m.get("endDate"),
        "fee_coef": to_num(m.get("feeCoefficient")),
        "game_start": m.get("gameStartTime"),
        "yes_side": who or None,   # the team/player YES stands for, even when it's already in the title
    }


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    slug TEXT PRIMARY KEY, title TEXT, category TEXT,
    bid REAL, ask REAL, volume REAL, end_date TEXT,
    last_seen REAL, open INTEGER DEFAULT 1,
    settle REAL, last_settle_check REAL
);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, slug TEXT, title TEXT, category TEXT,
    kind TEXT, tag TEXT, direction INTEGER, move_cents REAL,
    bid0 REAL, ask0 REAL, vol_delta REAL, fee_coef REAL
);
CREATE INDEX IF NOT EXISTS sig_slug ON signals(slug);
CREATE INDEX IF NOT EXISTS sig_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS mk_open ON markets(open, settle);
CREATE TABLE IF NOT EXISTS marks (
    signal_id INTEGER, horizon INTEGER, bid REAL, ask REAL, ts REAL,
    PRIMARY KEY (signal_id, horizon)
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, kind TEXT, event TEXT, detail TEXT
);
CREATE TABLE IF NOT EXISTS status (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS price_photos (
    ts REAL, slug TEXT, title TEXT, bid REAL, ask REAL, hours_left REAL, fee_coef REAL
);
CREATE INDEX IF NOT EXISTS pp_photo_slug ON price_photos(slug);
CREATE INDEX IF NOT EXISTS pp_photo_ts ON price_photos(ts);
CREATE TABLE IF NOT EXISTS links (
    us_slug TEXT, src TEXT, other_id TEXT, other_title TEXT, url TEXT,
    score REAL, bid REAL, ask REAL, updated REAL
);
"""


def db_connect(path):
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def set_status(con, **kv):
    for k, v in kv.items():
        con.execute("INSERT OR REPLACE INTO status(k, v) VALUES (?, ?)", (k, str(v)))


# --------------------------------------------------------------------------- #
# The lab
# --------------------------------------------------------------------------- #

class Lab:
    def __init__(self, cfg):
        self.cfg = cfg
        self.api = Api(cfg)
        self.con = db_connect(cfg["db_path"])
        self.con.executescript(SCHEMA)
        # Signals from before line moves were sorted by size/toll keep their own row
        try:
            self.con.execute("ALTER TABLE signals ADD COLUMN url TEXT")
        except sqlite3.OperationalError:
            pass  # already there
        self.con.execute("UPDATE signals SET tag='old (unsorted)' WHERE tag='no volume data'")
        # One-time cleanup: multi-outcome alerts from before the "adds up to ~$1" check
        if not self.con.execute("SELECT 1 FROM status WHERE k='alerts_cleaned'").fetchone():
            self.con.execute("DELETE FROM alerts")
            set_status(self.con, alerts_cleaned=1)
        self.con.commit()
        self.hist = {}        # slug -> deque of (ts, mid, volume)
        # After a restart, start each market's price history from the last saved price,
        # so price moves can be spotted right away instead of after a full window.
        try:
            since = now_ts() - self.cfg["move_window_minutes"] * 60
            for r in self.con.execute("SELECT slug, bid, ask, volume, last_seen FROM markets "
                                      "WHERE open=1 AND last_seen > ? AND bid IS NOT NULL AND ask IS NOT NULL",
                                      (since,)):
                self.hist[r["slug"]] = deque([(r["last_seen"], (r["bid"] + r["ask"]) / 2, r["volume"] or 0)])
            if self.hist:
                log.info("picked up saved prices for %d markets", len(self.hist))
        except Exception as e:
            log.info("no saved prices to pick up: %s", e)
        self.vol_deltas = {}  # slug -> deque of recent per-scan volume increases
        self.cooldown = {}    # (slug, kind) -> ts of last signal
        self.current = {}     # slug -> parsed market from the latest scan
        self.last_events = 0.0
        self.paper = paper.PaperDesk(self.con, cfg)
        self.debug_raw = {}
        self.paper.book_fn = self.book_levels
        try:      # hidden test bots, fake money only, in their own database
            import shadow as _shadow
            self.shadow = _shadow.Shadow(cfg, cfg["db_path"], self.book_levels)
            self.con.execute("ATTACH DATABASE ? AS shadowdb", (self.shadow.path,))
            self.shadow_attached = True
        except Exception as e:
            log.warning("shadow lab not started: %s", e)
            self.shadow = None
        if self.shadow is not None:
            self.shadow.main = self.paper           # promoted test bots also bet on the Home page
        import real as _real
        self.paper.on_buy = lambda bot, p, side, title: _real.on_paper_buy(self.con, self.cfg, bot, p, side, title)
        self.event_titles = {}  # market slug -> its event's title
        self.event_slugs = {}   # market slug -> its event's slug (for links)
        self.samples = []       # a few raw markets with short names, for /debug
        self.cycles = 0
        self.cross = None
        self.cross_saved = 0.0
        self.sharp = None
        try:
            import sharp
            self.sharp = sharp.SharpOdds(cfg, HERE)
            row = self.con.execute("SELECT v FROM status WHERE k='sharp_state'").fetchone()
            if row and row[0]:
                self.sharp.load(row[0], now_ts())   # keep odds + 'what moved' across restarts
        except Exception as e:
            log.warning("Sportsbook Picker off: %s", e)
        self.sharp_seen = []
        self.revenge = None
        try:
            import revenge
            import sharp as _sharp
            self.revenge = revenge.Rematches(cfg, self.con)
            self.revenge_matcher = _sharp.SharpOdds(cfg, HERE)   # same Polymarket game matching as the Sharp Picker
            self.odds_matcher = _sharp.SharpOdds(cfg, HERE)      # for the ESPN Odds Picker
        except Exception as e:
            log.warning("Revenge Bot off: %s", e)
        if sources and (cfg["use_kalshi"] or cfg["use_polymarket"]):
            self.cross = sources.CrossMarkets(cfg, lambda base: Api(dict(cfg, api_base=base)))
            threading.Thread(target=self.cross_loop, daemon=True).start()

    def remember_raw(self, kind, data):
        """Keep a small raw sample of what the API sent, shown on /debug."""
        try:
            self.debug_raw[kind] = json.dumps(data, default=str)[:3000]
            set_status(self.con, debug_raw=json.dumps(self.debug_raw))
        except Exception:
            pass

    def book_levels(self, slug):
        """
        The order book for a market's YES side: how many contracts are really
        for sale (asks) or wanted (bids) at each price. None if unavailable.
        """
        try:
            data = self.api.book(slug)
        except Exception as e:
            log.warning("order book failed for %s: %s", slug, e)
            return None
        if not data:
            return None
        if "book" not in self.debug_raw:
            self.remember_raw("book", data)

        def side(keys):
            for k in keys:
                v = find_list(data, k)
                if v is not None:
                    out = []
                    for lvl in v:
                        if not isinstance(lvl, dict):
                            continue
                        px = to_price(lvl.get("px") or lvl.get("price") or lvl.get("p"))
                        qty = to_num(lvl.get("qty") or lvl.get("quantity") or lvl.get("size") or lvl.get("shares"))
                        if px is not None and qty:
                            out.append((px, qty))
                    return out
            return []

        bids = side(("bids", "bid", "buys"))
        asks = side(("offers", "asks", "ask", "sells"))
        if not bids and not asks:
            return None
        traded = to_num(find_key(data, "sharesTraded")) or 0.0
        return {"bids": sorted(bids, reverse=True), "asks": sorted(asks), "traded": traded}

    def full_title(self, slug, title):
        ev = self.event_titles.get(slug)
        if ev and ev.lower() not in title.lower():
            return "%s - %s" % (ev, title)
        return title

    def _memory_guard(self):
        """If the robot ever grows too big, restart it cleanly (the service brings it back in 10 seconds)
        instead of letting it fill the server's memory and freeze everything, website included."""
        try:
            with open("/proc/self/status") as f:
                rss_mb = next(int(line.split()[1]) for line in f if line.startswith("VmRSS")) / 1024.0
        except Exception:
            return
        limit = self.cfg.get("memory_limit_mb", 1100)
        set_status(self.con, memory_mb="%.0f" % rss_mb)
        if rss_mb > limit:
            log.warning("memory guard: robot using %.0f MB (limit %d MB), restarting cleanly", rss_mb, limit)
            try:
                set_status(self.con, last_memory_restart=str(time.time()))
                self.con.commit()
            except Exception:
                pass
            os._exit(3)

    def game_of(self, slug):
        """Which game/event a market belongs to, so bots don't pile onto one game.
        The teams in the title come first: a game's winner, spread, total and player-prop markets
        can sit in different events, but they all name the same 'A vs. B'."""
        title = self.full_title(slug, self.current.get(slug, {}).get("title", slug))
        key = matchup_key(title)
        if key:
            return key
        ev = self.event_slugs.get(slug)
        if ev:
            return ev
        return title.split(" - ")[0].lower()

    def market_url(self, slug):
        ev = self.event_slugs.get(slug)
        if ev:
            return event_link(ev)
        return "https://polymarket.us/market/%s" % slug

    def match_view(self):
        """US markets with the event's title added, so short names like
        'Giannis Antetokounmpo' become 'NBA Players to Average 30+ PPG - Giannis Antetokounmpo'."""
        out = {}
        for slug, p in list(self.current.items()):
            out[slug] = {"title": self.full_title(slug, p["title"]), "end": p.get("end")}
        return out

    def cross_loop(self):
        """Background: re-read Kalshi + main Polymarket and re-match every few minutes."""
        while not self.current:
            time.sleep(5)
        while True:
            start = now_ts()
            try:
                self.cross.refresh(self.match_view())
            except Exception:
                log.exception("other-exchange refresh failed")
            import memtrim
            memtrim.trim()                 # reading ~55,000 Kalshi markets leaves a lot to clean up
            time.sleep(max(30, self.cfg["cross_refresh_minutes"] * 60 - (now_ts() - start)))

    # ---- one scan ------------------------------------------------------- #
    def apply_switches(self):
        """On/off buttons on the dashboard win over config.json."""
        try:
            row = self.con.execute("SELECT v FROM status WHERE k='bot_switch'").fetchone()
            sw = json.loads(row[0]) if row and row[0] else {}
        except Exception:
            sw = {}
        try:      # one time (Jack, Dec 18): pause the losers, turn on the two promoted in-game bots
            done = self.con.execute("SELECT v FROM status WHERE k='dec18_switches'").fetchone()
            if not done:
                for b in ("Snapback Live", "Consistency Checker", "Dip Flipper", "Momentum Live", "Rise Flipper"):
                    sw[b] = False
                for b in ("LIVE Rise Soccer", "LIVE Fade NBA"):
                    sw[b] = True
                self.con.execute("INSERT OR REPLACE INTO status VALUES ('bot_switch', ?)", (json.dumps(sw),))
                self.con.execute("INSERT OR REPLACE INTO status VALUES ('dec18_switches', '1')")
                self.con.commit()
        except Exception:
            log.exception("one-time bot switches failed")
        enabled = set(self.cfg.get("paper_bots", list(paper.BOTS)))
        for bot, on in sw.items():
            if bot in paper.BOTS:
                (enabled.add if on else enabled.discard)(bot)
        if enabled != self.paper.enabled:
            log.info("bots on: %s", ", ".join(sorted(enabled)))
        self.paper.enabled = enabled

    def cycle(self):
        self.apply_switches()
        t0 = now_ts()

        def progress(n):
            set_status(self.con, scan_progress="%d markets read so far (%s)" % (n, iso(now_ts())),
                       scan_progress_ts=now_ts(),
                       api_requests=self.api.requests, api_errors=self.api.errors)
            self.con.commit()
            log.info("scan in progress: %d markets read", n)
            ALIVE["t"] = time.time()

        samples = []

        def parse_and_sample(m):
            p = parse_market(m)
            if p and "total_market" not in self.debug_raw and "total in" in p["title"].lower():
                self.debug_raw["total_market"] = json.dumps(m, default=str)[:3000]
            if p and len(samples) < 4 and len(p["title"].split()) <= 3:
                keep = {k: m.get(k) for k in ("slug", "question", "title", "subtitle", "titleShort",
                                              "category", "subject", "marketSides", "sportsMarketType")}
                samples.append(json.dumps(keep, default=str)[:2500])
            return p

        plist, raw_count = self.api.all_open_markets(self.cfg["page_size"], progress, parse_and_sample)
        if samples:
            set_status(self.con, samples=json.dumps(samples))
        parsed = {p["slug"]: p for p in plist}
        plist = None
        self.current = parsed
        ALIVE["t"] = time.time()
        self._memory_guard()
        if now_ts() - getattr(self, "_last_real_check", 0) > 1800:   # real account: read-only check, 2x/hour
            self._last_real_check = now_ts()
            try:
                import real as _real
                set_status(self.con, real_account=json.dumps(_real.check_account(), default=str)[:4000])
            except Exception as e:
                log.info("real account check skipped: %s", e)
        tn = now_ts()
        if tn - getattr(self, "_last_prune", 0) > 1800:   # every 30 min: forget markets that are gone
            self._last_prune = tn
            try:
                for d in (self.hist, self.vol_deltas):
                    for slug in [k for k in d if k not in parsed]:
                        del d[slug]
                gone = self.con.execute("DELETE FROM marks WHERE signal_id IN "
                                        "(SELECT id FROM signals WHERE ts < ?)", (tn - 45 * 86400,)).rowcount
                gone += self.con.execute("DELETE FROM signals WHERE ts < ?", (tn - 45 * 86400,)).rowcount
                self.con.execute("DELETE FROM alerts WHERE ts < ?", (tn - 30 * 86400,))
                log.info("tidy-up: tracking %d markets in memory, removed %d old diary rows", len(self.hist), gone)
            except Exception as e:
                log.info("tidy-up skipped: %s", e)
        try:   # Edge Finder: a price photo of each near-term market every 6 hours
            self._photo_seen = getattr(self, "_photo_seen", {})
            rows = []
            for slug, p in parsed.items():
                if tn - self._photo_seen.get(slug, 0) < 6 * 3600:
                    continue
                if not (0.02 < p["mid"] < 0.98) or p["ask"] - p["bid"] > 0.04:
                    continue
                # only real game start times: "market end" can be after a match already started, and a live
                # match's stale prices made some Edge Finder rules look far too good
                when = paper.parse_ts(p.get("game_start"))
                if not when or not (0 < when - tn < 4 * 86400):
                    continue
                self._photo_seen[slug] = tn
                rows.append((tn, slug, self.full_title(slug, p["title"]), p["bid"], p["ask"],
                             (when - tn) / 3600.0, p.get("fee_coef")))
            if rows:
                self.con.executemany("INSERT INTO price_photos VALUES (?,?,?,?,?,?,?)", rows)
            for slug in [k for k in self._photo_seen if k not in parsed]:
                del self._photo_seen[slug]
            if tn - getattr(self, "_last_photo_prune", 0) > 86400:
                self._last_photo_prune = tn
                self.con.execute("DELETE FROM price_photos WHERE ts < ?", (tn - 60 * 86400,))
        except Exception as e:
            log.info("price photos skipped: %s", e)
        try:   # game start times for open bets, for the Bet schedule page
            open_slugs = [r[0] for r in self.con.execute("SELECT DISTINCT slug FROM paper_positions WHERE status='open'")]
            row = self.con.execute("SELECT v FROM status WHERE k='game_starts'").fetchone()
            keep = json.loads(row[0]) if row and row[0] else {}
            keep = {s: v for s, v in keep.items() if s in open_slugs}    # remember starts of markets no longer listed
            keep.update({s: parsed[s]["game_start"] for s in open_slugs if s in parsed and parsed[s].get("game_start")})
            set_status(self.con, game_starts=json.dumps(keep))
        except Exception as e:
            log.info("game start save skipped: %s", e)
        n_signals = 0
        for p in parsed.values():
            n_signals += self.detect(p, t0)
        n_signals += self.detect_gaps(parsed, t0)
        self.save_markets(parsed, t0)
        self.mark_signals(t0)
        self.settle_closed(t0)
        settles = {r["slug"]: r["settle"] for r in self.con.execute(
            "SELECT m.slug, m.settle FROM markets m JOIN paper_positions p ON p.slug=m.slug "
            "WHERE p.status='open' AND m.settle IS NOT NULL")}
        self.paper.update(parsed, t0, self.full_title, self.market_url, settles, self.game_of)
        if getattr(self, "shadow", None):
            self.shadow.update(parsed, t0, self.full_title, self.market_url, self.game_of)
        if self.sharp:
            try:
                self.sharp.refresh(t0)
                found = self.sharp.match(parsed, self.full_title, t0)
                self.sharp_seen = self.paper.sharp_bets(found, parsed, t0, self.full_title, self.market_url,
                                                        self.game_of)
                st = self.sharp.status()
                st["seen"] = sorted(self.sharp_seen, key=lambda x: -x["edge"])[:20]
                set_status(self.con, sharp=json.dumps(st))
                set_status(self.con, sharp_state=self.sharp.save())
            except Exception as e:
                log.warning("Sportsbook Picker problem: %s", e)
        if self.revenge:
            try:
                self.revenge.step(t0)
                games = self.revenge.revenge_games(t0)
                self.revenge_matcher.games = games
                found = self.revenge_matcher.match(parsed, self.full_title, t0) if games else []
                info = {"%s @ %s" % (g["away"], g["home"]): g["revenge"] for g in games}
                self.paper.revenge_bets(found, info, parsed, t0, self.full_title, self.market_url, self.game_of)
                odds = self.revenge.odds_games(t0)
                self.odds_matcher.games = odds
                ofound = self.odds_matcher.match(parsed, self.full_title, t0) if odds else []
                self.paper.odds_bets("ESPN Odds Picker", ofound, parsed, t0, self.full_title, self.market_url,
                                     self.game_of, self.cfg.get("espn_min_edge_cents", 3))
                try:   # CFB Dog, CBB Home Value, Injury News, Fade the Public
                    if not hasattr(self, "picks"):
                        import picks as _picks
                        import sharp as _sharp
                        self.picks = _picks.Picks(self.con, self.revenge, self.cfg)
                        self.picks_matcher = _sharp.SharpOdds(self.cfg, HERE)
                    pgames, pinfo = self.picks.select(t0)
                    self.picks_matcher.games = pgames
                    pfound = self.picks_matcher.match(parsed, self.full_title, t0) if pgames else []
                    for _bot, _info in pinfo.items():
                        self.paper.pick_bets(_bot, pfound, _info, parsed, t0, self.full_title, self.market_url,
                                             self.game_of)
                    labels = {m[3] for m in pfound}
                    set_status(self.con, picks=json.dumps({
                        b: {"spots": len(pinfo.get(b, {})), "matched": len(set(pinfo.get(b, {})) & labels)}
                        for b in ("CFB Dog Bot", "CBB Home Value Bot", "Injury News Bot", "Fade the Public Bot")}))
                except Exception as e:
                    log.warning("new ESPN bots problem: %s", e)
                rs = self.revenge.status(t0)
                rs.update({"rematches": len(games), "matched": len(found), "odds_games": len(odds),
                           "odds_matched": len(ofound)})
                set_status(self.con, revenge=json.dumps(rs))
            except Exception as e:
                log.warning("Revenge Bot problem: %s", e)
        try:   # what fee numbers Polymarket is actually sending, for the self-check
            seen = {}
            for _p in parsed.values():
                k = "none" if _p.get("fee_coef") is None else "%g" % _p["fee_coef"]
                seen[k] = seen.get(k, 0) + 1
            set_status(self.con, fee_seen=json.dumps(seen))
        except Exception:
            pass
        set_status(self.con, paper_skipped=json.dumps(self.paper.skipped),
                   paper_enabled=json.dumps(sorted(self.paper.enabled)))
        if t0 - self.last_events >= self.cfg["events_every_minutes"] * 60:
            self.last_events = t0
            try:
                self.event_sums(t0)
            except Exception as e:  # events endpoint is optional
                log.warning("multi-outcome check skipped: %s", e)
        self.cycles += 1
        set_status(self.con, last_cycle=t0, markets_raw=raw_count,
                   markets_tracked=len(parsed), cycle_seconds=round(now_ts() - t0, 1),
                   api_requests=self.api.requests, api_errors=self.api.errors,
                   cycles=self.cycles, last_error="", scan_progress="")
        self.con.commit()
        log.info("scan: %d markets (%d usable), %d new signals, %.1fs",
                 raw_count, len(parsed), n_signals, now_ts() - t0)
        import memtrim
        memtrim.trim()                     # hand unused memory back after every scan

    # ---- detectors -------------------------------------------------------- #
    def detect(self, p, t):
        cfg = self.cfg
        slug = p["slug"]
        h = self.hist.setdefault(slug, deque())
        prev = h[-1] if h else None
        h.append((t, p["mid"], p["volume"]))
        window = cfg["move_window_minutes"] * 60
        while h and t - h[0][0] > window + cfg["poll_seconds"] * 1.5:
            h.popleft()
        if prev is None:
            return 0

        spread_c = (p["ask"] - p["bid"]) * 100
        has_volume = p["volume"] > 0
        # Polymarket US often reports volume 0 in the market list, so only
        # apply the volume filter when a real number is available.
        if has_volume and p["volume"] < cfg["min_volume"]:
            return 0
        if spread_c > cfg["max_spread_cents"]:
            return 0
        # Penny markets (under 5c / over 95c): tiny wiggles look like huge moves
        if p["mid"] < cfg["min_price"] or p["mid"] > 1 - cfg["min_price"]:
            return 0

        made = 0
        vol_step = max(0.0, p["volume"] - prev[2])
        vd = self.vol_deltas.setdefault(slug, deque(maxlen=60))

        # 1) Line move: price moved X cents inside the window
        start = h[0]
        move_c = (p["mid"] - start[1]) * 100
        if abs(move_c) >= cfg["move_threshold_cents"]:
            vol_in_window = max(0.0, p["volume"] - start[2])
            if abs(p["mid"] - 0.5) <= 0.011 and spread_c <= 2.01:
                # Jumping to exactly ~50/50 is usually a market maker resetting quotes
                tag = "jumped to 50c"
            else:
                size = "big move" if abs(move_c) >= 10 else "small move"
                toll = "cheap toll" if spread_c <= 2.01 else "pricey toll"
                tag = "%s, %s" % (size, toll)
                if has_volume:
                    tag += ", on volume" if vol_in_window >= cfg["on_volume_min"] else ", thin"
            if self.fire(p, t, "line move", tag, 1 if move_c > 0 else -1,
                         move_c, vol_in_window):
                made += 1

        # 2) Volume spike: a much bigger burst of trading than usual (whale proxy)
        if len(vd) >= 10 and vol_step >= cfg["volume_spike_min"]:
            typical = statistics.median(vd) or 1.0
            if vol_step >= cfg["volume_spike_multiple"] * typical:
                step_move = (p["mid"] - prev[1]) * 100
                if abs(step_move) >= 0.5:
                    direction = 1 if step_move > 0 else -1
                    tag = "price moved"
                else:
                    direction = 0
                    tag = "price flat"
                if self.fire(p, t, "volume spike", tag, direction, step_move, vol_step):
                    made += 1
        vd.append(vol_step)
        return made

    def detect_gaps(self, parsed, t):
        """3) Price gap: Kalshi or the main Polymarket prices the same question differently."""
        cx = self.cross
        if not cx or not cx.updated:
            return 0
        if cx.updated != self.cross_saved:
            self.save_links(cx, t)
        if t - cx.updated > self.cfg["cross_refresh_minutes"] * 60 * 3:
            return 0  # other prices too old to trust
        made = 0
        max_spread = self.cfg["max_spread_cents"]
        for slug, links in cx.links.items():
            p = parsed.get(slug)
            if not p or (p["ask"] - p["bid"]) * 100 > max_spread:
                continue
            for o, score in links:
                if (o["ask"] - o["bid"]) * 100 > max_spread:
                    continue
                gap = ((o["bid"] + o["ask"]) / 2.0 - p["mid"]) * 100
                if abs(gap) < self.cfg["gap_cents"]:
                    continue
                tag = "10c+ gap" if abs(gap) >= 10 else "%d-10c gap" % self.cfg["gap_cents"]
                o_mid = (o["bid"] + o["ask"]) / 2.0
                if self.fire(p, t, "gap vs " + o["src"], tag, 1 if gap > 0 else -1, gap, 0.0, o_mid):
                    made += 1
        return made

    def save_links(self, cx, t):
        rows = []
        for slug, links in cx.links.items():
            for o, score in links:
                rows.append((slug, o["src"], o["id"], o["title"], o["url"], round(score, 3),
                             o["bid"], o["ask"], cx.updated))
        self.con.execute("DELETE FROM links")
        self.con.executemany("INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?)", rows)
        set_status(self.con, cross=json.dumps({"counts": cx.counts, "errors": cx.errors,
                                               "updated": cx.updated}))
        self.cross_saved = cx.updated

    def fire(self, p, t, kind, tag, direction, move_c, vol_delta, target=None):
        key = (p["slug"], kind)
        if t - self.cooldown.get(key, 0) < self.cfg["signal_cooldown_minutes"] * 60:
            return False
        self.cooldown[key] = t
        coef = p["fee_coef"] if p["fee_coef"] is not None else self.cfg["fee_coefficient"]
        self.con.execute(
            "INSERT INTO signals(ts, slug, title, category, kind, tag, direction, "
            "move_cents, bid0, ask0, vol_delta, fee_coef, url) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (t, p["slug"], self.full_title(p["slug"], p["title"]), p["category"], kind, tag,
             direction, round(move_c, 2), p["bid"], p["ask"], vol_delta, coef,
             self.market_url(p["slug"])))
        log.info("SIGNAL %s (%s) %+.1fc  %s", kind, tag, move_c, p["title"][:70])
        try:
            self.paper.on_signal(kind, tag, direction, p, t, self.full_title(p["slug"], p["title"]),
                                 self.market_url(p["slug"]), target, self.game_of(p["slug"]), move_c)
            if getattr(self, "shadow", None):
                self.shadow.on_signal(kind, tag, direction, p, t, self.full_title(p["slug"], p["title"]),
                                      self.market_url(p["slug"]), self.game_of(p["slug"]), move_c)
        except Exception:
            log.exception("paper bots failed on a signal")
        return True

    def event_sums(self, t):
        """Multi-outcome check: outcome prices in one event should add up to ~$1."""
        events = self.api.open_events(self.cfg["page_size"])
        gap = self.cfg["sum_gap_cents"] / 100.0
        found = 0
        titles, ev_slugs = {}, {}
        for ev in events:
            for m in ev.get("markets") or []:
                if m.get("slug") and ev.get("title"):
                    titles[m["slug"]] = ev["title"]
                if m.get("slug") and ev.get("slug"):
                    ev_slugs[m["slug"]] = ev["slug"]
        self.event_titles = titles
        self.event_slugs = ev_slugs
        try:   # fix links of bets saved with a bad link (bought right after a restart, before events were read)
            fixed = 0
            for pid, slug, url in self.con.execute("SELECT id, slug, url FROM paper_positions WHERE opened_ts > ?",
                                                   (t - 30 * 86400,)).fetchall():
                ev = ev_slugs.get(slug)
                if ev and url != event_link(ev):
                    self.con.execute("UPDATE paper_positions SET url=? WHERE id=?", (event_link(ev), pid))
                    fixed += 1
            if fixed:
                log.info("fixed %d bet links", fixed)
        except Exception as e:
            log.info("link fix skipped: %s", e)
        for ev in events:
            mkts = ev.get("markets") or []
            if len(mkts) < 3:
                continue
            asks, bids, ok = 0.0, 0.0, True
            for m in mkts:
                cur = self.current.get(m.get("slug") or "")
                if not cur:
                    ok = False
                    break
                asks += cur["ask"]
                bids += cur["bid"]
            if not ok:
                continue
            mids = (asks + bids) / 2.0
            if not (0.85 <= mids <= 1.15):
                continue  # outcomes aren't one-winner-only, so the $1 rule doesn't apply
            name = ev.get("title") or ev.get("slug") or "?"
            if asks < 1.0 and 0.95 <= mids <= 1.05:
                # Looks like one-winner-only and cheap: the Bundle Bot checks the real order book
                try:
                    legs = [self.current[m["slug"]] for m in mkts]
                    self.paper.bundle_check(name, legs, t, self.market_url)
                except Exception as e:
                    log.warning("bundle check failed for %s: %s", name, e)
            if asks < 1 - gap:
                detail = "Buying every outcome costs $%.2f (< $1). %d outcomes." % (asks, len(mkts))
            elif bids > 1 + gap:
                detail = "Selling every outcome pays $%.2f (> $1). %d outcomes." % (bids, len(mkts))
            else:
                continue
            recent = self.con.execute(
                "SELECT 1 FROM alerts WHERE event=? AND ts>?", (name, t - 3600)).fetchone()
            if recent:
                continue
            self.con.execute("INSERT INTO alerts(ts, kind, event, detail) VALUES (?,?,?,?)",
                             (t, "multi-outcome", name, detail))
            found += 1
        log.info("multi-outcome check: %d events, %d alerts", len(events), found)

    # ---- bookkeeping ------------------------------------------------------ #
    def save_markets(self, parsed, t):
        rows = [(p["slug"], self.full_title(p["slug"], p["title"]), p["category"], p["bid"], p["ask"],
                 p["volume"], p["end"], t) for p in parsed.values()]
        self.con.executemany(
            "INSERT INTO markets(slug, title, category, bid, ask, volume, end_date, last_seen, open) "
            "VALUES (?,?,?,?,?,?,?,?,1) ON CONFLICT(slug) DO UPDATE SET "
            "title=excluded.title, category=excluded.category, bid=excluded.bid, "
            "ask=excluded.ask, volume=excluded.volume, end_date=excluded.end_date, "
            "last_seen=excluded.last_seen, open=1", rows)
        # A single scan sometimes misses a few markets, so only call a market
        # closed once it has been missing for a while
        self.con.execute(
            "UPDATE markets SET open=0 WHERE last_seen < ? AND open=1",
            (t - self.cfg.get("closed_after_missing_minutes", 20) * 60,))

    def mark_signals(self, t):
        """Record the price at each horizon after a signal."""
        for hz in HORIZONS:
            rows = self.con.execute(
                "SELECT s.id, s.slug FROM signals s LEFT JOIN marks k "
                "ON k.signal_id=s.id AND k.horizon=? "
                "WHERE k.signal_id IS NULL AND s.ts <= ?", (hz, t - hz * 60)).fetchall()
            for r in rows:
                cur = self.current.get(r["slug"])
                if cur:
                    self.con.execute(
                        "INSERT OR IGNORE INTO marks(signal_id, horizon, bid, ask, ts) "
                        "VALUES (?,?,?,?,?)", (r["id"], hz, cur["bid"], cur["ask"], t))

    def settle_closed(self, t):
        """Look up final results for closed markets that have signals."""
        gap = self.cfg["settle_check_minutes"] * 60
        # 1) Markets where a bot has money riding: always first, checked every time they're due
        bets = self.con.execute(
            "SELECT m.slug FROM markets m WHERE m.open=0 AND m.settle IS NULL "
            "AND (m.last_settle_check IS NULL OR m.last_settle_check < ?) "
            "AND (m.slug IN (SELECT slug FROM paper_positions WHERE status='open')" +
            ("     OR m.slug IN (SELECT slug FROM shadowdb.paper_positions WHERE status='open')"
             if getattr(self, "shadow_attached", False) else "") +
            "     OR m.slug IN (SELECT slug FROM paper_positions WHERE exit_why LIKE 'market closed, no result%' "
            "                   AND closed_ts > ?)) LIMIT 80",
            (t - min(gap, 600), t - 14 * 86400)).fetchall()
        # 2) Then recent signal markets (for the scoreboard), with whatever room is left
        room = max(0, 50 - len(bets))
        sigs = self.con.execute(
            "SELECT m.slug FROM markets m WHERE m.open=0 AND m.settle IS NULL "
            "AND (m.last_settle_check IS NULL OR m.last_settle_check < ?) "
            "AND m.slug IN (SELECT slug FROM signals WHERE ts > ?) "
            "ORDER BY m.last_settle_check IS NOT NULL, m.last_settle_check LIMIT ?",
            (t - gap, t - 3 * 86400, room)).fetchall() if room else []
        rows = list(bets) + list(sigs)
        seen_status = {}
        unknown = {}
        for r in rows:
            slug = r["slug"]
            value = None
            try:
                info = self.api.market(slug) or {}
                if "market_info" not in self.debug_raw:
                    self.remember_raw("market_info", info)
                status = str(find_key(info, "status") or "").upper()
                seen_status[slug] = status or "?"
                # Only trust a result once Polymarket says the market is really decided
                if "RESOLVED" in status or "SETTLED" in status:
                    data = self.api.settlement(slug)
                    if "settlement" not in self.debug_raw:
                        self.remember_raw("settlement", data)
                    # Only the official result field counts ({"settlement": 0 or 1}).
                    # Never fall back to a price: that's the last trade, not who won.
                    raw = None
                    if isinstance(data, dict):
                        raw = data.get("settlement")
                        if raw is None:
                            raw = find_key(data, "settlement")
                    value = to_price(raw) if raw is not None else None
                    if value is None and isinstance(raw, str):     # some results come as words
                        word = raw.strip().upper()
                        value = 1.0 if word in ("YES", "LONG", "TRUE", "WIN") else \
                            0.0 if word in ("NO", "SHORT", "FALSE", "LOSE") else None
                    if value is None:
                        unknown[slug] = json.dumps(data, default=str)[:400]
            except Exception as e:
                log.warning("settlement lookup failed for %s: %s", slug, e)
            # Usually 1 (won) or 0 (lost). A RESOLVED market can also settle in between (player didn't play,
            # fight changed, match abandoned): Polymarket then pays that fair price per contract, so we do too.
            if value is not None:
                value = 1.0 if value >= 0.98 else 0.0 if value <= 0.02 else round(value, 4)
            self.con.execute("UPDATE markets SET settle=?, last_settle_check=? WHERE slug=?",
                             (value, t, slug))
            if value is not None:
                log.info("settled %s at %.2f", slug, value)
        # For the self-check: what Polymarket says about markets our bets are waiting on
        if bets:
            try:
                prev = json.loads(self.con.execute("SELECT v FROM status WHERE k='settle_seen'").fetchone()[0])
            except Exception:
                prev = {}
            for r in bets:
                if r["slug"] in seen_status:
                    prev[r["slug"]] = [seen_status[r["slug"]], t]
            prev = dict(sorted(prev.items(), key=lambda kv: -kv[1][1])[:60])
            set_status(self.con, settle_seen=json.dumps(prev))
        if unknown:   # resolved, but the result looked odd: keep it so the self-check can show it to Claude
            set_status(self.con, settle_unknown=json.dumps(dict(list(unknown.items())[:5])))

    # ---- main loop -------------------------------------------------------- #
    def run_forever(self):
        while True:
            start = now_ts()
            try:
                self.cycle()
            except Exception as e:
                log.exception("scan failed")
                try:
                    set_status(self.con, last_error="%s at %s" % (e, iso(now_ts())))
                    self.con.commit()
                except Exception:
                    pass
            time.sleep(max(5, self.cfg["poll_seconds"] - (now_ts() - start)))


# --------------------------------------------------------------------------- #
# Scoring: would following / fading each signal have made money?
# --------------------------------------------------------------------------- #

def trade_result(sig, exit_bid, exit_ask, settle, strategy):
    """
    Profit per contract (dollars) for one simulated trade, after taker fees.
    'follow' buys in the direction of the move, 'fade' buys against it.
    Buys at the ask, sells at the bid (or holds to the final result).
    Returns (profit, cost) or None.
    """
    d = sig["direction"]
    if d == 0:
        return None
    buy_yes = (d > 0) == (strategy == "follow")
    coef = sig["fee_coef"]
    if buy_yes:
        entry = sig["ask0"]
        if settle is not None:
            exit_px, exit_fee = settle, 0.0
        else:
            exit_px = exit_bid
            exit_fee = fee(exit_px, coef)
    else:  # buy NO: costs 1 - yes_bid, sells for 1 - yes_ask
        entry = 1.0 - sig["bid0"]
        if settle is not None:
            exit_px, exit_fee = 1.0 - settle, 0.0
        else:
            exit_px = 1.0 - exit_ask
            exit_fee = fee(exit_px, coef)
    if entry <= 0:
        return None
    profit = exit_px - entry - fee(entry, coef) - exit_fee
    return profit, entry


_SCORE_CACHE = {"t": 0, "rows": None}


def scoreboard(con):
    """Cached for 30 minutes and only the last 7 days: it used to read EVERY signal, mark and finished
    market (100,000s of rows) on every dashboard load - every 30 seconds - which froze the small server."""
    if _SCORE_CACHE["rows"] is not None and time.time() - _SCORE_CACHE["t"] < 1800:
        return _SCORE_CACHE["rows"]
    rows = _scoreboard(con)
    _SCORE_CACHE.update(t=time.time(), rows=rows)
    return rows


def _scoreboard(con):
    since = time.time() - 7 * 86400
    sigs = {r["id"]: dict(r) for r in con.execute("SELECT * FROM signals WHERE ts > ?", (since,))}
    marks = {}
    for r in con.execute("SELECT m.* FROM marks m JOIN signals s ON s.id = m.signal_id WHERE s.ts > ?", (since,)):
        marks[(r["signal_id"], r["horizon"])] = (r["bid"], r["ask"])
    settles = {r["slug"]: r["settle"] for r in
               con.execute("SELECT DISTINCT m.slug, m.settle FROM markets m JOIN signals s ON s.slug = m.slug "
                           "WHERE m.settle IS NOT NULL AND s.ts > ?", (since,))}
    labels = {5: "5 min", 60: "1 hour", 1440: "1 day"}
    horizons = [(labels.get(h, "%g min" % h), h) for h in HORIZONS] + [("final result", None)]
    groups = {}
    for s in sigs.values():
        for strategy in ("follow", "fade"):
            for label, hz in horizons:
                if hz is None:
                    if s["slug"] not in settles:
                        continue
                    res = trade_result(s, None, None, settles[s["slug"]], strategy)
                else:
                    mk = marks.get((s["id"], hz))
                    if not mk:
                        continue
                    res = trade_result(s, mk[0], mk[1], None, strategy)
                if res is None:
                    continue
                key = (s["kind"], s["tag"], strategy, label)
                g = groups.setdefault(key, {"n": 0, "wins": 0, "profit": 0.0, "cost": 0.0})
                g["n"] += 1
                g["wins"] += 1 if res[0] > 0 else 0
                g["profit"] += res[0]
                g["cost"] += res[1]
    order = {label: i for i, (label, _) in enumerate(horizons)}
    rows = []
    for (kind, tag, strategy, label), g in groups.items():
        rows.append({
            "kind": kind, "tag": tag, "strategy": strategy, "horizon": label,
            "n": g["n"], "win": 100.0 * g["wins"] / g["n"],
            "avg_cents": 100.0 * g["profit"] / g["n"],
            "roi": 100.0 * g["profit"] / g["cost"] if g["cost"] else 0.0,
            "_o": order[label],
        })
    rows.sort(key=lambda r: (r["kind"], r["tag"], r["_o"], r["strategy"]))
    return rows


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #

# Swaps in fresh page content every 30 seconds without reloading (keeps scroll, no flash)
NAV_JS = """<script>
(function(){ var l = document.createElement('link'); l.rel = 'icon';
  l.href = "data:image/svg+xml," + encodeURIComponent("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>" +
    "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='#4DA3FF'/>" +
    "<stop offset='1' stop-color='#1F5FD6'/></linearGradient></defs>" +
    "<rect width='64' height='64' rx='15' fill='url(#g)'/>" +
    "<text x='32' y='42' font-family='Arial,Helvetica' font-weight='700' font-size='26' text-anchor='middle' fill='#FFFFFF'>PD</text></svg>");
  document.head.appendChild(l); })();
document.querySelectorAll('nav a').forEach(function(a){
  var h = a.getAttribute('href'), p = location.pathname;
  if ((h === '/' && p === '/') || (h !== '/' && p.indexOf(h) === 0)) a.classList.add('here'); });
</script>"""

LIVE_JS = NAV_JS + """<script>
(function(){
  var last = Date.now(), badge = document.getElementById('live');
  function tick(){ if (badge) { var s = Math.round((Date.now()-last)/1000);
      badge.textContent = s < 5 ? 'updated just now' : 'updated ' + s + 's ago'; } }
  async function refresh(){
    if (document.hidden) return;
    var a = document.activeElement;
    if (a && (a.tagName === 'INPUT' || a.tagName === 'SELECT')) return;
    if (document.querySelector('#pnlchart:hover')) return;
    try {
      var r = await fetch(location.href, {cache: 'no-store'});
      if (!r.ok) return;
      var doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      var m = doc.querySelector('main'), cur = document.querySelector('main');
      if (!m || !cur) return;
      cur.innerHTML = m.innerHTML;
      var hs = doc.querySelector('header .status'), ch = document.querySelector('header .status');
      if (hs && ch) ch.innerHTML = hs.innerHTML;
      cur.querySelectorAll('script').forEach(function(old){
        var n = document.createElement('script'); n.textContent = old.textContent; old.replaceWith(n); });
      last = Date.now(); tick();
    } catch (e) {}
  }
  setInterval(refresh, 30000); setInterval(tick, 1000);
  document.addEventListener('visibilitychange', function(){ if (!document.hidden) refresh(); });
})();
</script>"""

# The top menu, in plain words (hover a tab to see what it's for). Replaces each page's own menu.
NAV_TABS = [
    ("/", "Home", "Your money at a glance: real account and pretend wallet"),
    ("/real", "Real money", "Rise Holder's real bets, every one, with results"),
    ("/bots", "Bots", "Every bot: switch them on or off, see how each is doing"),
    ("/schedule", "My bets", "Every open bet, sorted by when the game starts"),
    ("/history", "Bet history", "Open and finished pretend bets, and where each bot's profit came from"),
    ("/pnl", "P&amp;L", "How each bot's profit changed over time"),
    ("/lab", "Bot report card", "Which bots have a real edge and which are just lucky"),
    ("/edge", "Edge Finder", "Test betting ideas (like college football underdogs) on past games"),
    ("/prices", "Live prices", "Search every Polymarket market and its price"),
    ("/signals", "Signals", "Behind the scenes: price jumps, scoreboard, other exchanges, phone alerts"),
    ("/check", "Self-check", "Is the robot working? Copy this page to Claude"),
]
NAV_HTML = "<nav>%s</nav>" % "".join("<a href='%s' title=\"%s\">%s</a>" % t for t in
                                     [(h, tip, name) for h, name, tip in NAV_TABS])
NAV_RE = re.compile(rb"<nav>.*?</nav>", re.S)

CSS = """
@import url('https://fonts.googleapis.com/css2?family=Barlow:wght@400;500;600;700&family=Barlow+Condensed:wght@500;600;700&display=swap');
/* Poly Desk: "press box at night". Calm slate panels, one scoreboard-amber accent, numbers in condensed type. */
:root{--night:#0F151C;--stand:#161E27;--stand2:#1D2733;--line:#253140;--line2:#2F3D4F;--chalk:#E7ECF1;--dug:#8D99A8;
  --amber:#F4B93E;--win:#3FCF8E;--loss:#F26D6D;--link:#8DBAF2;--r:12px}
*{box-sizing:border-box}
html{scroll-padding-top:70px}
body{font-family:Barlow,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:var(--night);color:var(--chalk);
  font-size:14.5px;line-height:1.5;-webkit-font-smoothing:antialiased}

/* ---------- top bar ---------- */
header{position:sticky;top:0;z-index:5;padding:0 28px;height:60px;display:flex;gap:22px;align-items:center;flex-wrap:nowrap;
  background:rgba(15,21,28,.92);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
h1{font-family:'Barlow Condensed',sans-serif;font-size:23px;font-weight:700;margin:0;letter-spacing:.4px;
  display:flex;align-items:center;gap:10px;white-space:nowrap}
h1::before{content:'PD';display:inline-flex;align-items:center;justify-content:center;width:28px;height:28px;
  border-radius:7px;background:var(--amber);color:var(--night);font:700 12.5px Barlow,Arial,sans-serif;letter-spacing:.3px}
nav{display:flex;gap:2px;height:100%}
nav a{color:var(--dug);text-decoration:none;font-size:14px;font-weight:600;padding:0 10px;white-space:nowrap;display:flex;align-items:center;
  border-bottom:2px solid transparent;margin-bottom:-1px;transition:color .15s}
nav a:hover{color:var(--chalk)}
nav a.here{color:var(--chalk);border-bottom-color:var(--amber)}
header .status{margin-left:auto;font-size:13px;color:var(--dug);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}

/* ---------- page ---------- */
main{padding:8px 32px 64px;max-width:1480px;margin:0 auto}
h2{font-family:'Barlow Condensed',sans-serif;font-size:23px;font-weight:600;margin:40px 0 10px;letter-spacing:.3px}
h3{font-size:16px;font-weight:600;margin:28px 0 8px}
.muted{color:var(--dug);font-size:13.5px}
p.muted{max-width:82ch}
a{color:var(--link);text-decoration-thickness:1px;text-underline-offset:3px}
a:focus-visible,button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
.pos{color:var(--win)}.neg{color:var(--loss)}
.card,.bcard,.note,.chartbox,.today,pre.diary,.err{border-radius:var(--r)}

/* ---------- tables ---------- */
table{border-collapse:collapse;width:100%;font-size:13.5px;margin-top:6px}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dug);font-weight:600;font-size:12.5px;position:sticky;top:60px;background:var(--night);z-index:1;
  border-bottom:1px solid var(--line2)}
tbody tr:hover td,tr:hover td{background:rgba(29,39,51,.7)}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
td.job{max-width:60ch}
td.job,div.job{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;border-bottom:0}
.card table th,.note table th{background:var(--stand);top:0}

/* ---------- panels ---------- */
.pill{padding:1px 9px;border-radius:999px;background:var(--stand2);color:var(--dug);font-size:12px;font-weight:600;vertical-align:2px}
.err{background:#2A1A1F;padding:12px 16px;margin-top:14px;border:1px solid #4A2A31;border-left:3px solid var(--loss)}
.note{background:var(--stand);padding:14px 18px;font-size:14px;line-height:1.6;margin-top:14px;border:1px solid var(--line)}
.card{background:var(--stand);border:1px solid var(--line);padding:14px 18px 15px;min-width:150px}
.card .k{color:var(--dug);font-size:13px;font-weight:500}
.card .v{font-family:'Barlow Condensed',sans-serif;font-size:27px;font-weight:600;margin-top:3px;
  font-variant-numeric:tabular-nums;letter-spacing:.3px;line-height:1.15}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin:14px 0}
.cards .card{min-width:0}
@media (min-width:1200px){.cards{grid-template-columns:minmax(0,2.2fr) repeat(5,minmax(0,1fr))}}
@media (max-width:1199px){.cards .card:first-child{grid-column:1/-1}}
.cards .card .v{font-size:25px}
/* the one loud thing: the running-bots scoreboard */
.cards .card:first-child{background:var(--stand2);border-color:var(--line2);box-shadow:inset 3px 0 0 var(--amber);padding-left:22px}
.cards .card:first-child .v{font-size:42px;font-weight:700;line-height:1.05;margin-top:6px}

/* today strip */
.today{display:flex;flex-wrap:wrap;gap:0;margin:14px 0 6px;border:1px solid var(--line);overflow:hidden;width:fit-content;max-width:100%;background:var(--stand)}
.today .seg{padding:9px 18px;border-right:1px solid var(--line);display:flex;flex-direction:column}
.today .seg:last-child{border-right:0}
.today .k{font-size:12.5px;color:var(--dug)}
.today .v{font-family:'Barlow Condensed',sans-serif;font-size:21px;font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums}
.today .v small{font-family:Barlow,sans-serif;font-size:13px;font-weight:600}
.today .seg:first-child{background:var(--stand2)}

/* ---------- controls ---------- */
button{font:inherit}
button.sw{font:600 12px Barlow,system-ui;border-radius:999px;padding:4px 12px;cursor:pointer;white-space:nowrap;flex-shrink:0;
  border:1px solid var(--line2);background:transparent;color:var(--dug);transition:color .15s,border-color .15s}
button.sw.on{border-color:rgba(63,207,142,.45);color:var(--win);background:rgba(63,207,142,.07)}
button.sw:hover{color:var(--chalk);border-color:var(--dug)}
input,select{font:inherit;background:var(--stand);color:var(--chalk);border:1px solid var(--line2);border-radius:8px;padding:7px 11px}
.chartbox{background:var(--stand) !important;border:1px solid var(--line);border-radius:var(--r) !important}
#live{font-size:12.5px}
tr.off td{opacity:.5}tr.off:hover td{opacity:.85}
.stag{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;font-weight:600;color:var(--chalk);
  background:var(--stand2);border-radius:999px;padding:1px 9px 1px 7px;margin-right:8px;vertical-align:1px;white-space:nowrap}
.stag::before{content:'';width:7px;height:7px;border-radius:50%;background:var(--c)}

/* ---------- bot cards ---------- */
.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px;margin:12px 0}
.bcard{background:var(--stand);padding:15px 17px;display:flex;flex-direction:column;gap:7px;border:1px solid var(--line);
  transition:border-color .15s}
.bcard:hover{border-color:var(--line2)}
.bcard.off{opacity:.55}.bcard.off:hover{opacity:.9}
.bhead{display:flex;align-items:center;justify-content:space-between;gap:8px}
.bname{font-weight:600;color:var(--chalk);text-decoration:none;font-size:15.5px}
.bname:hover{text-decoration:underline}
.bhead form{margin-left:0 !important}
.bpnl{font-family:'Barlow Condensed',sans-serif;font-size:30px;font-weight:700;line-height:1.05;font-variant-numeric:tabular-nums}
.bpnl small{font-family:Barlow,sans-serif;font-size:13px;font-weight:600;margin-left:4px}
.bmeta{color:var(--dug);font-size:12.5px}
.brow{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:12.5px;color:var(--dug)}
.bwin{min-width:70px}.bwin .wbar{margin-top:4px}
.since{font-size:12px;color:var(--dug)}
.bjob{font-size:12.5px;color:var(--dug);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
  overflow:hidden;border-top:1px solid var(--line);padding-top:8px;margin-top:3px}
details.paused{margin-top:10px}
details.paused summary{cursor:pointer;color:var(--dug);font-weight:600;padding:8px 0}
details.paused summary:hover{color:var(--chalk)}

/* ---------- search / chips ---------- */
form.search{display:flex;gap:8px;margin:16px 0 10px;max-width:640px}
form.search input{flex:1;padding:10px 13px;font-size:15px}
form.search button{font:600 14px Barlow,sans-serif;background:var(--amber);color:var(--night);border:0;border-radius:8px;
  padding:0 20px;cursor:pointer}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0 6px}
.chip{font-size:12.5px;font-weight:600;color:var(--dug);background:var(--stand);border:1px solid var(--line);border-radius:999px;
  padding:3px 12px;text-decoration:none}
.chip:hover{color:var(--chalk);border-color:var(--line2)}
.chip.here{color:var(--night);background:var(--amber);border-color:var(--amber)}

/* ---------- small meters / badges ---------- */
.chance{display:flex;align-items:center;gap:8px;justify-content:flex-end}
.chance span{min-width:34px}
.cbar{width:70px;height:5px;background:var(--stand2);border-radius:3px}
.cbar i{display:block;height:5px;border-radius:3px;background:var(--link)}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12.5px;font-weight:600;white-space:nowrap}
.badge.wait{background:var(--stand2);color:var(--dug)}
.badge.good{background:rgba(63,207,142,.15);color:var(--win)}
.badge.bad{background:rgba(242,109,109,.15);color:var(--loss)}
.badge.lean-good{background:rgba(63,207,142,.07);color:#9FE3C0}
.badge.lean-bad{background:rgba(242,109,109,.07);color:#F3AAAA}
.badge.warn{background:rgba(244,185,62,.15);color:var(--amber)}
.wbar{height:4px;background:var(--stand2);border-radius:2px;margin-top:4px;min-width:44px}
.wbar i{display:block;height:4px;border-radius:2px;background:var(--dug)}

/* ---------- self-check ---------- */
.chk{list-style:none;padding:0;margin:16px 0;max-width:1040px;background:var(--stand);border:1px solid var(--line);border-radius:var(--r)}
.chk li{display:grid;grid-template-columns:90px 210px 1fr;gap:12px;padding:10px 16px;border-bottom:1px solid var(--line);align-items:start}
.chk li:last-child{border-bottom:0}
.chk li .name{font-weight:600}
.chk li .sub{grid-column:3;color:var(--dug);font-size:13px;padding-left:0}
.copybtn{font:600 14px Barlow,sans-serif;background:var(--amber);color:var(--night);border:0;border-radius:8px;
  padding:10px 18px;cursor:pointer}
.copybtn:hover{filter:brightness(1.07)}
pre.diary{background:var(--stand);border:1px solid var(--line);padding:14px 16px;font-size:12.5px;white-space:pre-wrap;max-width:1040px}

/* ---------- phones ---------- */
@media (max-width:1250px){nav a{padding:0 7px;font-size:13.5px}}
@media (max-width:900px){header{height:auto;flex-wrap:wrap;padding:10px 16px;gap:6px 14px}nav{height:auto;flex-wrap:wrap}
  nav a{padding:6px 9px;border-bottom:0;border-radius:6px}nav a.here{background:var(--stand2);box-shadow:inset 0 -2px 0 var(--amber)}
  header .status{margin-left:0;width:100%;font-size:12px}th{top:0}}
@media (max-width:700px){.chk li{grid-template-columns:86px 1fr}.chk li .detail,.chk li .sub{grid-column:1/-1}
  header{position:static}main{padding:4px 14px 40px}#live{display:none}
  .card .v{font-size:24px}.cards .card:first-child .v{font-size:36px}
  th{position:static}.cards{grid-template-columns:1fr 1fr}
  table{display:block;overflow-x:auto;white-space:nowrap}td.job{white-space:normal;min-width:260px}}
@media (prefers-reduced-motion:reduce){*{transition:none !important}}
"""


def esc(x):
    return html.escape("" if x is None else str(x))


def cls(v):
    return "pos" if v > 0 else ("neg" if v < 0 else "")



def equity_svg(points, start):
    """Tiny line chart of wallet value over time (inline SVG, no libraries)."""
    if len(points) < 2:
        return "<p class='muted'>The chart appears after about 10 minutes.</p>"
    w, h, pad = 900, 180, 30
    ts = [p[0] for p in points]
    vs = [p[1] for p in points] + [start]
    lo, hi = min(vs), max(vs)
    if hi - lo < 1:
        lo, hi = lo - 1, hi + 1
    t0, t1 = ts[0], ts[-1] or 1

    def xy(t, v):
        x = pad + (w - 2 * pad) * ((t - t0) / ((t1 - t0) or 1))
        y = h - pad - (h - 2 * pad) * ((v - lo) / (hi - lo))
        return x, y

    line = " ".join("%.1f,%.1f" % xy(t, v) for t, v in points)
    _, sy = xy(t0, start)
    color = "#3fb950" if points[-1][1] >= start else "#f85149"
    return ("<svg viewBox='0 0 %d %d' style='width:100%%;max-width:900px;height:auto'>"
            "<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' stroke='#444' stroke-dasharray='4 4'/>"
            "<text x='%d' y='%.1f' fill='#8b93a3' font-size='11'>start $%s</text>"
            "<polyline fill='none' stroke='%s' stroke-width='2' points='%s'/>"
            "<text x='%d' y='16' fill='#8b93a3' font-size='11'>$%s</text>"
            "<text x='%d' y='%d' fill='#8b93a3' font-size='11'>$%s</text></svg>") % (
        w, h, pad, w - pad, sy, sy, pad + 4, sy - 4, "{:,.0f}".format(start), color, line,
        pad, "{:,.0f}".format(hi), pad, h - 6, "{:,.0f}".format(lo))


SWITCH_TOKEN = {"v": ""}   # set by make_handler: a secret only our own pages know


def switch_button(bot, on, back):
    """A small pause / turn-on button (a form, so it works without JavaScript)."""
    if not SWITCH_TOKEN["v"]:
        return ""
    return ("<form method='post' action='/switch' style='display:inline;margin-left:8px'>"
            "<input type='hidden' name='bot' value='%s'><input type='hidden' name='on' value='%d'>"
            "<input type='hidden' name='t' value='%s'><input type='hidden' name='back' value='%s'>"
            "<button class='sw %s' title='%s'>%s</button></form>" % (
                esc(bot), 0 if on else 1, SWITCH_TOKEN["v"], esc(back), "off" if on else "on",
                "Stop new bets (open bets still finish normally)" if on else "Start placing bets again",
                "&#10074;&#10074; Pause" if on else "&#9654; Turn on"))


def since_fix(con, bot, total_pnl):
    """Profit counting only bets made after the bot's rules were last fixed (temporary column)."""
    since = paper.parse_ts(paper.RULES_CHANGED.get(bot))
    if not since:
        return "<td class='n muted'>same</td>"
    r = con.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='closed' THEN pnl ELSE qty*mark_px - cost END), 0), COUNT(*) "
        "FROM paper_positions WHERE bot=? AND opened_ts >= ?", (bot, since)).fetchone()
    return "<td class='n %s'>%+.2f <span class='muted'>(%d bets)</span></td>" % (cls(r[0]), r[0], r[1])


def render_check(text):
    """The self-check, easy to read, with a one-click copy of the plain text for Claude."""
    rows, subs, diary, in_diary = [], {}, [], False
    for line in text.splitlines():
        if line.startswith("Recent warnings"):
            in_diary = True
            continue
        if in_diary:
            if line.strip():
                diary.append(line.strip())
            continue
        m = re.match(r"\[(OK|WARN|PROBLEM)\]\s+([^:]+):\s*(.*)", line)
        if m:
            rows.append([m.group(1), m.group(2), m.group(3), []])
        elif line.startswith(" ") and rows and line.strip():
            rows[-1][3].append(line.strip())
    n_bad = sum(1 for r in rows if r[0] == "PROBLEM")
    n_warn = sum(1 for r in rows if r[0] == "WARN")
    verdict = ("<span class='badge bad'>%d problem%s</span>" % (n_bad, "" if n_bad == 1 else "s") if n_bad else
               "<span class='badge warn'>%d to look at</span>" % n_warn if n_warn else
               "<span class='badge good'>all healthy &#10003;</span>")
    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Self-check - Poly Desk</title>",
           "<style>%s</style></head><body>" % CSS,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a><a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
           "<a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav></header><main>",
           "<h2 style='display:flex;gap:12px;align-items:center'>Self-check %s</h2>" % verdict,
           "<p class='muted'>Something look off? Press the button and paste it to Claude.</p>",
           "<p><button class='copybtn' id='copy'>Copy for Claude</button> "
           "<span class='muted' id='copied'></span> &nbsp; <a class='muted' href='/check?text=1'>plain text</a></p>",
           "<textarea id='raw' style='position:absolute;left:-9999px' readonly>%s</textarea>" % esc(text),
           "<ul class='chk'>"]
    tag = {"OK": "good", "WARN": "warn", "PROBLEM": "bad"}
    word = {"OK": "OK", "WARN": "Look at", "PROBLEM": "Problem"}
    for lvl, name, detail, extra in rows:
        out.append("<li><span><span class='badge %s'>%s</span></span><span class='name'>%s</span>"
                   "<span class='detail'>%s</span>%s</li>" % (
                       tag[lvl], word[lvl], esc(name), esc(detail),
                       "".join("<span class='sub'>%s</span>" % esc(x) for x in extra)))
    out.append("</ul><h2>Robot's diary</h2><p class='muted'>Warnings and errors since its last restart.</p>")
    out.append("<pre class='diary'>%s</pre>" % (esc("\n".join(diary)) if diary and diary != ["none"] else
                                                "Nothing to report."))
    out.append("""</main><script>
document.getElementById('copy').addEventListener('click', function(){
  var t = document.getElementById('raw'), msg = document.getElementById('copied');
  function done(){ msg.textContent = 'Copied! Now paste it to Claude.'; }
  function fallback(){ t.select(); try { document.execCommand('copy'); done(); }
    catch (e) { msg.textContent = 'Open the plain text version and copy it.'; } }
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(t.value).then(done, fallback); return; }
  fallback();
});
</script>""" + NAV_JS + "</body></html>")
    return "".join(out)


def win_bar(wins, n):
    if not n:
        return "-"
    pct = 100.0 * wins / n
    return ("%.0f%%<div class='wbar'><i style='width:%.0f%%'></i></div>" % (pct, pct))


def today_strip(con):
    """One scoreboard line: how the running bots did today (Central time)."""
    try:
        import pnl as pnl_page
        from datetime import datetime as _dt
        bots = pnl_page.running_bots(con)
        midnight = _dt.now(pnl_page.CHI).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        ph = ",".join("?" * len(bots))
        rows = con.execute("SELECT bot, COUNT(*), COALESCE(SUM(pnl),0) FROM paper_positions WHERE status='closed' "
                           "AND closed_ts >= ? AND bot IN (%s) GROUP BY bot" % ph, [midnight] + bots).fetchall()
        opened = con.execute("SELECT COUNT(*) FROM paper_positions WHERE opened_ts >= ? AND bot IN (%s)" % ph,
                             [midnight] + bots).fetchone()[0]
    except Exception:
        return ""
    total = sum(r[2] for r in rows)
    done = sum(r[1] for r in rows)
    best = max(rows, key=lambda r: r[2]) if rows else None
    worst = min(rows, key=lambda r: r[2]) if rows else None

    def seg(k, v, c=""):
        return "<div class='seg'><span class='k'>%s</span><span class='v %s'>%s</span></div>" % (k, c, v)
    parts = [seg("Today", "%s$%.2f" % ("+" if total >= 0 else "-", abs(total)), cls(total)),
             seg("Bets placed", "%d" % opened), seg("Bets finished", "%d" % done)]
    if best and best[2] > 0:
        parts.append(seg("Best bot", "%s <small class='pos'>+$%.2f</small>" % (esc(best[0]), best[2])))
    if worst and worst[2] < 0:
        parts.append(seg("Worst bot", "%s <small class='neg'>-$%.2f</small>" % (esc(worst[0]), -worst[2])))
    return "<div class='today'>%s</div>" % "".join(parts)


def luck_inner(con, bot):
    """Just the badge (and note), for bot cards."""
    td = luck_meter(con, bot)
    return re.sub(r"^<td[^>]*>|</td></tr>$", "", td)


def since_fix_text(con, bot):
    since = paper.parse_ts(paper.RULES_CHANGED.get(bot))
    if not since:
        return ""
    r = con.execute(
        "SELECT COALESCE(SUM(CASE WHEN status='closed' THEN pnl ELSE qty*mark_px - cost END), 0), COUNT(*) "
        "FROM paper_positions WHERE bot=? AND opened_ts >= ?", (bot, since)).fetchone()
    return "<div class='since'>Since rules fix: <b class='%s'>%s$%.2f</b> (%d bets)</div>" % (
        cls(r[0]), "+" if r[0] >= 0 else "-", abs(r[0]), r[1])


def luck_meter(con, bot):
    """
    Is a bot's result real, or could plain luck explain it? Looks at every finished
    bet: the average profit per bet compared with how much bets swing around.
    Needs 20+ finished bets. With many bots running, one will look good by luck,
    so the bar for "probably real" is set high (2.5, not the usual 2).
    """
    since = paper.parse_ts(paper.RULES_CHANGED.get(bot)) or 0
    note = ", since rules fix" if since else ""
    pnls = [r[0] for r in con.execute("SELECT pnl FROM paper_positions WHERE bot=? AND status='closed' "
                                      "AND pnl IS NOT NULL AND opened_ts >= ?", (bot, since))]
    n = len(pnls)
    if n < 20:
        return ("<td><span class='badge wait'>too early</span> <span class='muted'>%d/20 bets%s</span></td></tr>"
                % (n, note))
    mean = sum(pnls) / n
    var = sum((x - mean) ** 2 for x in pnls) / (n - 1)
    sd = var ** 0.5
    score = mean / (sd / n ** 0.5) if sd > 0 else 0.0
    if score >= 2.5:
        txt, c = "probably a real edge &#10003;", "good"
    elif score <= -2.5:
        txt, c = "probably really losing &#10005;", "bad"
    elif score >= 1:
        txt, c = "looks good, could be luck", "lean-good"
    elif score <= -1:
        txt, c = "looks bad, could be luck", "lean-bad"
    else:
        txt, c = "could be luck either way", "wait"
    return "<td title='score %.1f from %d bets'><span class='badge %s'>%s</span>%s</td></tr>" % (
        score, n, c, txt, (" <span class='muted'>(" + note[2:] + ")</span>") if note else "")


def render_wallet(con, section="home"):
    """section: home (real money + pretend wallet), real, bots, history (sportsbook picker, open/finished bets)."""
    out = []
    try:
        import real as _real
        out.append(_real.dashboard_card(con, SWITCH_TOKEN["v"], esc))
    except Exception as e:
        out.append("<p class='muted'>Real money box error (tell Claude): %s</p>" % esc(e))
    real_html = "".join(out)
    if section == "real":
        return real_html
    out = []
    start = con.execute("SELECT v FROM paper_wallet WHERE k='start'").fetchone()
    if not start:
        return (real_html if section == "home" else "") + "<p class='muted'>Starting up...</p>"
    start = start[0]
    cash = con.execute("SELECT COALESCE(SUM(v),0) FROM paper_wallet WHERE k LIKE 'cash:%'").fetchone()[0]
    held = con.execute("SELECT COALESCE(SUM(qty*mark_px),0), COUNT(*) FROM paper_positions "
                       "WHERE status='open'").fetchone()
    equity = cash + held[0]
    pnl = equity - start
    # Same numbers for ONLY the bots still running (paused bots' old losses left out)
    en = con.execute("SELECT v FROM status WHERE k='paper_enabled'").fetchone()
    active = json.loads(en[0]) if en and en[0] else list(paper.BOTS)
    a_start = a_val = 0.0
    running_card = ''
    for bot in active:
        bs = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("start:" + bot,)).fetchone()
        bc = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone()
        if not bs or not bc:
            continue
        bh = con.execute("SELECT COALESCE(SUM(qty*mark_px),0) FROM paper_positions WHERE bot=? AND status='open'",
                         (bot,)).fetchone()[0]
        a_start += bs[0]
        a_val += bc[0] + bh
    if a_start:
        a_pnl = a_val - a_start
        running_card = ("<div class='card'><div class='k'>Profit / loss: running bots (%d)</div><div class='v %s'>%s$%s (%+.1f%%)"
                   "</div></div>" % (len(active), cls(a_pnl), "+" if a_pnl >= 0 else "-",
                                     "{:,.2f}".format(abs(a_pnl)), 100 * a_pnl / a_start))
    out.append("<h2>Pretend wallet</h2>")
    out.append(today_strip(con))
    out.append("<div class='cards'>")
    out.append(running_card)
    try:   # only bets that are fully finished (won or lost), running bots only; open bets left out
        ph = ",".join("?" * len(active))
        sr = con.execute("SELECT COUNT(*), COALESCE(SUM(pnl),0), COALESCE(SUM(pnl>0),0) FROM paper_positions "
                         "WHERE status='closed' AND (exit_why IS NULL OR exit_why NOT LIKE 'cancelled%%') "
                         "AND bot IN (%s)" % ph, list(active)).fetchone()
        s_n, s_pnl, s_won = sr[0] or 0, sr[1] or 0.0, sr[2] or 0
        out.append("<div class='card'><div class='k'>Settled bets only: running bots</div><div class='v %s'>%s$%s%s</div>"
                   "<div class='muted' style='font-size:13px'>%d finished bets, %d won (%.0f%%)</div></div>" % (
                       cls(s_pnl), "+" if s_pnl >= 0 else "-", "{:,.2f}".format(abs(s_pnl)),
                       " (%+.1f%%)" % (100 * s_pnl / a_start) if a_start else "",
                       s_n, s_won, 100.0 * s_won / s_n if s_n else 0))
    except Exception as e:
        log.info("settled card skipped: %s", e)
    for k, v, c in (("Wallet value (all bots)", "$" + "{:,.2f}".format(equity), ""),
                    ("All bots ever, incl. paused", "%s$%s (%+.1f%%)" % ("+" if pnl >= 0 else "-", "{:,.2f}".format(abs(pnl)),
                                                          100 * pnl / start), cls(pnl)),
                    ("Cash", "$" + "{:,.2f}".format(cash), ""),
                    ("In open bets", "$%s (%d)" % ("{:,.2f}".format(held[0]), held[1]), "")):
        out.append("<div class='card'><div class='k'>%s</div><div class='v %s'>%s</div></div>" % (k, c, v))
    out.append("</div>")
    pts = [(r[0], r[1]) for r in con.execute("SELECT ts, equity FROM paper_equity ORDER BY ts")]
    try:
        import pnl as pnl_page
        out.append("<h2>Running bots: P&amp;L % over time</h2>" + pnl_page.running_chart(con))
    except Exception as e:
        log.warning("chart problem: %s", e)
        out.append(equity_svg(pts[-2000:], start))

    wallet_html = "".join(out)
    if section == "home":
        return real_html + wallet_html
    out = []
    out.append("<h2>Bots</h2><p class='muted'>Each bot has its own pretend wallet, like separate players at a table, "
               "so their bets never cancel each other out. <b>Luck meter:</b> after 20+ finished bets, says whether "
               "a bot's result is probably real or could just be luck.</p>")
    sk = con.execute("SELECT v FROM status WHERE k='paper_skipped'").fetchone()
    sk = json.loads(sk[0]) if sk and sk[0] else {}
    if sk:
        out.append("<p class='muted'>Bets the bots wanted but skipped (real-life check of the order book): %s</p>" % (
            " &middot; ".join("%s: %d" % (esc(k), v) for k, v in sorted(sk.items(), key=lambda x: -x[1]))))
    ranked = []
    for bot, job in paper.BOTS.items():
        b_start = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("start:" + bot,)).fetchone()
        b_cash = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone()
        if not b_start or not b_cash:
            continue
        r = con.execute(
            "SELECT SUM(status='open'), SUM(status='closed'), SUM(status='closed' AND pnl>0), "
            "COALESCE(SUM(CASE WHEN status='open' THEN qty*mark_px END),0) "
            "FROM paper_positions WHERE bot=?", (bot,)).fetchone()
        value = b_cash[0] + r[3]
        ranked.append((value - b_start[0], bot, job, b_start[0], value, r[0] or 0, r[1] or 0, r[2] or 0))
    en = con.execute("SELECT v FROM status WHERE k='paper_enabled'").fetchone()
    enabled = set(json.loads(en[0])) if en and en[0] else set(paper.BOTS)
    ranked.sort(key=lambda r: (r[1] in enabled, r[0]), reverse=True)   # running bots first, best on top
    tags.learn_people(con, now_ts())
    try:
        import pnl as pnl_page
    except Exception:
        pnl_page = None

    def bot_card(b_pnl, bot, job, b_start, value, n_open, n_closed, wins):
        cum, run = [], 0.0
        for (x,) in con.execute("SELECT pnl FROM paper_positions WHERE bot=? AND status='closed' AND pnl IS NOT NULL "
                                "ORDER BY closed_ts", (bot,)):
            run += x
            cum.append(run)
        sp = pnl_page.spark(cum) if (pnl_page and len(cum) > 1) else "<span class='muted'>no finished bets yet</span>"
        on = bot in enabled
        return ("<div class='bcard%s'>"
                "<div class='bhead'><a class='bname' href='/bot?name=%s'>%s</a>%s</div>"
                "<div class='bpnl %s'>%s$%s <small>%+.1f%%</small></div>"
                "<div class='bmeta'>wallet $%s &middot; %d open &middot; %d finished</div>"
                "<div class='brow'><div class='bwin'>%s</div><div class='bspark'>%s</div></div>"
                "<div class='bluck'>%s</div>%s"
                "<div class='bjob' title='%s'>%s</div></div>") % (
            "" if on else " off", urllib.parse.quote(bot), esc(bot), switch_button(bot, on, "/bots"),
            cls(b_pnl), "+" if b_pnl >= 0 else "-", "{:,.2f}".format(abs(b_pnl)), 100 * b_pnl / b_start,
            "{:,.2f}".format(value), n_open, n_closed,
            ("win " + win_bar(wins, n_closed)) if n_closed else "<span class='muted'>win % -</span>", sp,
            luck_inner(con, bot), since_fix_text(con, bot), esc(job), esc(job))

    running = [r for r in ranked if r[1] in enabled]
    paused = [r for r in ranked if r[1] not in enabled]
    out.append("<div class='bgrid'>%s</div>" % "".join(bot_card(*r) for r in running))
    if paused:
        out.append("<details class='paused'><summary>Paused bots (%d)</summary><div class='bgrid'>%s</div></details>" % (
            len(paused), "".join(bot_card(*r) for r in paused)))
    try:
        offers = con.execute("SELECT title, url, px, sell_px, placed_ts FROM paper_orders "
                             "ORDER BY placed_ts DESC LIMIT 10").fetchall()
    except Exception:
        offers = []
    if offers:
        out.append("<p class='muted'><b>Store Bot offers waiting for a seller:</b> %s</p>" % " &middot; ".join(
            "%s (buy at %.0fc, then sell at %.0fc)" % (
                ("<a href='%s' target='_blank'>%s</a>" % (esc(r[1]), esc(r[0][:60]))) if r[1] else esc(r[0][:60]),
                r[2] * 100, r[3] * 100) for r in offers))
    if section == "bots":
        return "".join(out)
    out = []
    sh = con.execute("SELECT v FROM status WHERE k='sharp'").fetchone()
    sh = json.loads(sh[0]) if sh and sh[0] else None
    if sh:
        out.append("<h2>Sportsbook Picker: sportsbooks vs Polymarket</h2>")
        if not sh.get("has_key"):
            out.append("<p class='muted'>Waiting for the odds key (odds_api_key.txt on the server).</p>")
        else:
            out.append("<p class='muted'>%d games read from the sportsbooks, %d Polymarket markets matched. "
                       "Free credits left this month: %s.%s</p>" % (
                           sh.get("games", 0), sh.get("matched", 0),
                           "?" if sh.get("credits_left") is None else "%.0f" % sh["credits_left"],
                           (" <b>Problem:</b> " + esc(sh["error"])) if sh.get("error") else ""))
            if sh.get("seen"):
                out.append("<table><tr><th>Game</th><th>Team</th><th class='n'>Sportsbooks say</th>"
                           "<th class='n'>Polymarket</th><th class='n'>Best edge</th></tr>")
                for m in sh["seen"]:
                    out.append("<tr><td>%s</td><td>%s</td><td class='n'>%.0f%%</td><td class='n'>%.0f-%.0fc</td>"
                               "<td class='n %s'>%+.1fc (%s)</td></tr>" % (
                                   esc(m["game"]), esc(m["team"]), m["fair"] * 100, m["bid"] * 100, m["ask"] * 100,
                                   cls(m["edge"]), m["edge"] * 100, m["side"]))
                out.append("</table>")

    br = con.execute(
        "SELECT bot, COALESCE(exit_why,'?') AS ended, COUNT(*) AS n, SUM(pnl > 0) AS wins, SUM(pnl) AS total, "
        "MAX(pnl) AS best FROM paper_positions WHERE status='closed' "
        "GROUP BY bot, COALESCE(exit_why,'?') ORDER BY bot, total DESC").fetchall()
    if br:
        out.append("<h2>Where each bot's profit came from</h2><p class='muted'>If one bot's profit comes from a few huge wins, "
                   "check those bets before trusting it.</p>")
        out.append("<table><tr><th>Bot</th><th>How the bet ended</th><th class='n'>Bets</th><th class='n'>Wins</th>"
                   "<th class='n'>Total profit</th><th class='n'>Biggest single win</th></tr>")
        for r in br:
            out.append("<tr><td>%s</td><td>%s</td><td class='n'>%d</td><td class='n'>%d</td>"
                       "<td class='n %s'>%+.2f</td><td class='n'>%+.2f</td></tr>" % (
                           esc(r["bot"]), esc(r["ended"]), r["n"], r["wins"] or 0, cls(r["total"] or 0),
                           r["total"] or 0, r["best"] or 0))
        out.append("</table>")
        for heading, order in (("Biggest pretend losses", "ASC"), ("Biggest pretend wins", "DESC")):
            big = con.execute("SELECT * FROM paper_positions WHERE status='closed' ORDER BY pnl %s LIMIT 8" % order).fetchall()
            out.append("<h2>%s</h2><table><tr><th>Bot</th><th>Bet</th><th>Side</th><th class='n'>Contracts</th>"
                       "<th class='n'>Bought</th><th class='n'>Sold</th><th class='n'>Profit</th><th>How it ended</th></tr>" % heading)
            for p in big:
                name = tags.bet_cell(p["title"], p["url"], p["slug"], esc)
                out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%.2f</td><td class='n'>%.0f&cent;</td>"
                           "<td class='n'>%.0f&cent;</td><td class='n %s'>%+.2f</td><td>%s</td></tr>" % (
                               esc(p["bot"]), name, esc(p["side"]), p["qty"] or 0, p["entry_px"] * 100,
                               (p["exit_px"] or 0) * 100, cls(p["pnl"] or 0), p["pnl"] or 0, esc(p["exit_why"])))
            out.append("</table>")

    rows = con.execute("SELECT * FROM paper_positions WHERE status='open' ORDER BY opened_ts DESC LIMIT 60").fetchall()
    out.append("<h2>Open pretend bets</h2><p class='muted'>\"Worth now\" = what real buyers would pay if sold right now. "
               "Favorites holds until the market ends, when a winning bet pays $1 per contract, "
               "so its open bets can look worse than they'll end up.</p>")
    if rows:
        out.append("<table><tr><th>Bot</th><th>Bet</th><th>Side</th><th class='n'>Contracts</th>"
                   "<th class='n'>Bought at</th><th class='n'>Worth now</th><th class='n'>Profit if sold</th>"
                   "<th>Opened</th></tr>")
        for p in rows:
            u = p["qty"] * (p["mark_px"] or 0) - p["cost"]
            name = tags.bet_cell(p["title"], p["url"], p["slug"], esc)
            out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%.2f</td><td class='n'>%.0f&cent;</td>"
                       "<td class='n'>%.0f&cent;</td><td class='n %s'>%+.2f</td><td>%s</td></tr>" % (
                           esc(p["bot"]), name, esc(p["side"]), p["qty"], p["entry_px"] * 100,
                           (p["mark_px"] or 0) * 100, cls(u), u, esc(iso(p["opened_ts"]))))
        out.append("</table>")
    else:
        out.append("<p class='muted'>No open bets yet. Bots buy when their job card says go.</p>")

    rows = con.execute("SELECT * FROM paper_positions WHERE status='closed' ORDER BY closed_ts DESC LIMIT 25").fetchall()
    out.append("<h2>Finished pretend bets</h2>")
    if rows:
        out.append("<table><tr><th>Bot</th><th>Bet</th><th>Side</th><th class='n'>Bought</th><th class='n'>Sold</th>"
                   "<th class='n'>Profit</th><th>Why sold</th><th>Closed</th></tr>")
        for p in rows:
            name = tags.bet_cell(p["title"], p["url"], p["slug"], esc)
            out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%.0f&cent;</td><td class='n'>%.0f&cent;</td>"
                       "<td class='n %s'>%+.2f</td><td>%s</td><td>%s</td></tr>" % (
                           esc(p["bot"]), name, esc(p["side"]), p["entry_px"] * 100, (p["exit_px"] or 0) * 100,
                           cls(p["pnl"] or 0), p["pnl"] or 0, esc(p["exit_why"]), esc(iso(p["closed_ts"]))))
        out.append("</table>")
    else:
        out.append("<p class='muted'>None yet. Momentum and Snapback sell 1 hour after buying.</p>")
    return "".join(out)


def render_prices(cfg, query):
    """Live prices page: search any Polymarket US market."""
    q = (query.get("q", [""])[0] or "").strip()
    cat = (query.get("cat", [""])[0] or "").strip()
    con = db_connect(cfg["db_path"])
    try:
        cats = [r[0] for r in con.execute(
            "SELECT category FROM markets WHERE open=1 GROUP BY category ORDER BY COUNT(*) DESC LIMIT 12")]
        sql, args = "SELECT * FROM markets WHERE open=1", []
        if q:
            for word in q.split()[:5]:
                sql += " AND title LIKE ?"
                args.append("%" + word + "%")
        if cat:
            sql += " AND category=?"
            args.append(cat)
        sql += " ORDER BY ABS((bid+ask)/2 - 0.5) ASC LIMIT 200"
        rows = con.execute(sql, args).fetchall()
        total = con.execute("SELECT COUNT(*) FROM markets WHERE open=1").fetchone()[0]
        tags.learn_people(con, now_ts())
        st = {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM status")}
    finally:
        con.close()
    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<title>Poly Desk - Live prices</title>",
           "<style>%s</style></head><body>" % CSS,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a><a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
           "<a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav>"
           "<span class='muted status'>%s open markets &middot; prices from %s</span>"
           "<span class='muted' id='live' style='margin-left:auto'>live</span></header><main>"
           % ("{:,}".format(total), esc(iso(float(st["last_cycle"])) if st.get("last_cycle") else "-"))]
    out.append("<form method='get' class='search'><input name='q' value='%s' placeholder='Search any market: Lakers, "
               "Chiefs, Bitcoin, Fed...' autocomplete='off'>%s<button>Search</button></form>" % (
                   esc(q), ("<input type='hidden' name='cat' value='%s'>" % esc(cat)) if cat else ""))

    def chip(label, value):
        href = "/prices?" + urllib.parse.urlencode(dict(([("q", q)] if q else []) + ([("cat", value)] if value else [])))
        return "<a class='chip%s' href='%s'>%s</a>" % (" here" if value == cat else "", esc(href), esc(label))
    out.append("<div class='chips'>%s%s</div>" % (chip("All", ""), "".join(chip(c.title(), c) for c in cats if c)))
    if not rows:
        out.append("<p class='muted'>No open markets match that. Try one word, like a team or a coin.</p>")
    else:
        out.append("<p class='muted'>%d markets%s. <b>Chance</b> = the YES price: 62&cent; means the market thinks "
                   "it's about 62%% likely.</p>" % (len(rows), ", closest races first" if not q else ""))
        out.append("<table class='prices'><tr><th>Market</th><th class='n'>Chance</th><th class='n'>Buy YES</th>"
                   "<th class='n'>Buy NO</th></tr>")
        for m in rows:
            mid = (m["bid"] + m["ask"]) / 2 * 100
            out.append("<tr><td>%s</td><td class='n'><div class='chance'><span>%.0f%%</span>"
                       "<div class='cbar'><i style='width:%.0f%%'></i></div></div></td>"
                       "<td class='n'>%.0f&cent;</td><td class='n'>%.0f&cent;</td></tr>" % (
                           tags.bet_cell(m["title"], "", m["slug"], esc, cut=140), mid, max(0, min(100, mid)),
                           m["ask"] * 100, (1 - m["bid"]) * 100))
        out.append("</table>")
    out.append("</main>" + LIVE_JS + "</body></html>")
    return "".join(out)


def render_dashboard(cfg, part="home"):
    con = db_connect(cfg["db_path"])
    try:
        st = {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM status")}
        last = float(st["last_cycle"]) if st.get("last_cycle") else None
        age = (now_ts() - last) if last else None
        cycle_s = float(st.get("cycle_seconds") or 0)
        prog_ts = float(st["scan_progress_ts"]) if st.get("scan_progress_ts") else 0
        # Healthy if a scan finished recently (allowing for long scans),
        # or a scan in progress reported back within the last 3 minutes.
        finished_ok = age is not None and age < max(cfg["poll_seconds"] * 3, cycle_s * 2 + 120)
        progressing = bool(st.get("scan_progress")) and now_ts() - prog_ts < 180
        healthy = finished_ok or progressing
        if finished_ok:
            state = "<span class='pos'>running</span>"
        elif progressing:
            state = "<span class='pos'>scanning</span>"
        else:
            state = "<span class='neg'>not scanning</span>"
        out = ["<!doctype html><html><head><meta charset='utf-8'>",
               "<meta name='viewport' content='width=device-width,initial-scale=1'>",
               "<title>%s - Poly Desk</title>" % {"home": "Home", "real": "Real money", "bots": "Bots",
                                                  "history": "Bet history", "signals": "Signals"}.get(part, "Home"),
               "<style>%s</style></head><body>" % CSS]
        out.append("<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a><a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a><a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav>")
        out.append("<span class='muted status' title='%s markets tracked, last scan %s (%ss)'>%s</span>"
                   "<span class='muted' id='live' style='display:none'>live</span>" % (
            esc(st.get("markets_tracked", "0")), esc(iso(last)), esc(st.get("cycle_seconds", "-")), state))
        out.append("</header><main>")
        if st.get("scan_progress") and not finished_ok:
            out.append("<div class='note'>Scanning: %s</div>" % esc(st["scan_progress"]))
        if st.get("last_error"):
            out.append("<div class='err'>Last error: %s</div>" % esc(st["last_error"]))

        n_sig = con.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        if part != "signals":
            if part == "real":
                out.append("<h2>Real money</h2>")
            out.append(render_wallet(con, part))
            if part == "real":
                try:
                    import real as _real
                    out.append(_real.full_table(con, esc))
                except Exception as e:
                    out.append("<p class='muted'>Real bets list error (tell Claude): %s</p>" % esc(e))
            out.append("</main>" + LIVE_JS + "</body></html>")
            return "".join(out)
        out.append("<h2>Signals</h2><p class='muted'>Behind the scenes: what the robot watches. Phone alerts, the "
                   "signal scoreboard, the latest price jumps and other exchanges.</p>")
        if cfg.get("ntfy_topic"):
            out.append("<div class='note'>📱 <b>Phone alerts:</b> in the free <b>ntfy</b> app, "
                       "tap <b>+</b> and subscribe to <code>%s</code>. "
                       "Your phone buzzes if the robot stops scanning for 15+ minutes. "
                       "<a href='/test-alert'>Send a test alert</a></div>" % esc(cfg["ntfy_topic"]))
        out.append("<h2>Scoreboard</h2>")
        out.append("<div class='note'>Each row is a simulated $1-per-contract trade on every signal of that type: "
                   "<b>follow</b> buys in the direction the price moved, <b>fade</b> bets it snaps back. "
                   "Buys at the ask, sells at the bid, taker fees included. A trigger is only worth trading if it "
                   "stays green with a big sample (100+ signals) across several weeks. %d signals so far.</div>" % n_sig)
        rows = scoreboard(con)
        if rows:
            out.append("<table><tr><th>Trigger</th><th>Type</th><th>Strategy</th><th>Checked at</th>"
                       "<th class='n'>Signals</th><th class='n'>Win %</th><th class='n'>Avg &cent;/contract</th>"
                       "<th class='n'>Return</th></tr>")
            for r in rows:
                out.append("<tr><td>%s</td><td><span class='pill'>%s</span></td><td>%s</td><td>%s</td>"
                           "<td class='n'>%d</td><td class='n'>%.0f%%</td><td class='n %s'>%+.2f</td>"
                           "<td class='n %s'>%+.1f%%</td></tr>" % (
                               esc(r["kind"]), esc(r["tag"]), esc(r["strategy"]), esc(r["horizon"]),
                               r["n"], r["win"], cls(r["avg_cents"]), r["avg_cents"],
                               cls(r["roi"]), r["roi"]))
            out.append("</table>")
        else:
            out.append("<p class='muted'>No scored signals yet. The first scores appear 5 minutes after the first signal.</p>")

        out.append("<h2>Latest signals</h2>")
        sigs = con.execute("SELECT * FROM signals ORDER BY ts DESC LIMIT 60").fetchall()
        if sigs:
            out.append("<table><tr><th>Time</th><th>Bet</th><th>Category</th><th>Trigger</th>"
                       "<th class='n'>Move &cent;</th><th>Follow bet</th><th>Fade bet</th></tr>")
            for s in sigs:
                url = s["url"] if "url" in s.keys() and s["url"] else ""
                name = esc(s["title"])
                if url:
                    name = "<a href='%s' target='_blank' style='color:#8ab4f8'>%s</a>" % (esc(url), name)
                d = s["direction"]
                yes_ask, no_ask = s["ask0"] * 100, (1 - s["bid0"]) * 100
                if d > 0:
                    follow, fade = "Buy YES @ %.0f&cent;" % yes_ask, "Buy NO @ %.0f&cent;" % no_ask
                elif d < 0:
                    follow, fade = "Buy NO @ %.0f&cent;" % no_ask, "Buy YES @ %.0f&cent;" % yes_ask
                else:
                    follow = fade = "-"
                out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%s <span class='pill'>%s</span></td>"
                           "<td class='n %s'>%+.1f</td><td>%s</td><td>%s</td></tr>" % (
                               esc(iso(s["ts"])), name, esc(s["category"]), esc(s["kind"]),
                               esc(s["tag"]), cls(s["move_cents"]), s["move_cents"], follow, fade))
            out.append("</table>")
        else:
            out.append("<p class='muted'>No signals yet. Line moves need at least %d minutes of history.</p>"
                       % cfg["move_window_minutes"])

        out.append("<h2>Other exchanges</h2>")
        cross = json.loads(st["cross"]) if st.get("cross") else None
        if not cross:
            out.append("<p class='muted'>Reading Kalshi and the main Polymarket... first results in about 10 minutes.</p>")
        else:
            bits = []
            for name in ("Kalshi", "Polymarket"):
                c = cross["counts"].get(name)
                if name in cross["errors"]:
                    bits.append("%s: <span class='neg'>error</span> (%s)" % (name, esc(cross["errors"][name])))
                elif c:
                    bits.append("%s: %s markets read, <b>%s matched</b> to Polymarket US" % (
                        name, "{:,}".format(c["markets"]), "{:,}".format(c["matched"])))
            out.append("<p class='muted'>%s &middot; updated %s</p>" % (" &middot; ".join(bits), esc(iso(cross["updated"]))))
            gaps = con.execute(
                "SELECT l.*, m.title AS us_title, m.bid AS us_bid, m.ask AS us_ask FROM links l "
                "JOIN markets m ON m.slug=l.us_slug AND m.open=1 "
                "ORDER BY ABS((l.bid+l.ask)/2 - (m.bid+m.ask)/2) DESC LIMIT 30").fetchall()
            if gaps:
                out.append("<div class='note'>Biggest price differences for the same question. "
                           "Check that the two questions really match: a big gap is often a bad match, not free money.</div>")
                out.append("<table><tr><th>Polymarket US</th><th class='n'>US price</th><th>Other exchange</th>"
                           "<th class='n'>Their price</th><th class='n'>Gap &cent;</th><th class='n'>Match</th></tr>")
                for g in gaps:
                    us_mid = (g["us_bid"] + g["us_ask"]) / 2 * 100
                    o_mid = (g["bid"] + g["ask"]) / 2 * 100
                    out.append("<tr><td>%s</td><td class='n'>%.0f&cent;</td><td>%s: <a href='%s' style='color:#8ab4f8'>%s</a></td>"
                               "<td class='n'>%.0f&cent;</td><td class='n %s'>%+.0f</td><td class='n'>%.0f%%</td></tr>" % (
                                   esc(g["us_title"]), us_mid, esc(g["src"]), esc(g["url"]), esc(g["other_title"]),
                                   o_mid, cls(o_mid - us_mid), o_mid - us_mid, g["score"] * 100))
                out.append("</table>")

        out.append("<h2>Multi-outcome alerts</h2>")
        al = con.execute("SELECT * FROM alerts ORDER BY ts DESC LIMIT 30").fetchall()
        if al:
            out.append("<div class='note'>Only a real opportunity if the outcomes can't both happen. "
                       "Check the market rules first.</div><table><tr><th>Time</th><th>Event</th><th>Detail</th></tr>")
            for a in al:
                out.append("<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                    esc(iso(a["ts"])), esc(a["event"]), esc(a["detail"])))
            out.append("</table>")
        else:
            out.append("<p class='muted'>None yet.</p>")

        out.append("<h2>Biggest volume right now</h2><table><tr><th>Market</th><th>Category</th>"
                   "<th class='n'>Bid</th><th class='n'>Ask</th><th class='n'>Volume</th></tr>")
        for m in con.execute("SELECT * FROM markets WHERE open=1 ORDER BY volume DESC LIMIT 25"):
            out.append("<tr><td>%s</td><td>%s</td><td class='n'>%.0f&cent;</td><td class='n'>%.0f&cent;</td>"
                       "<td class='n'>%s</td></tr>" % (esc(m["title"]), esc(m["category"]), m["bid"] * 100,
                                                       m["ask"] * 100, "{:,.0f}".format(m["volume"] or 0)))
        out.append("</table>")
        out.append("<p class='muted'>Read-only research tool. It places no trades. Not financial advice. "
                   "API requests: %s, errors: %s.</p>" % (esc(st.get("api_requests", 0)), esc(st.get("api_errors", 0))))
        out.append("</main>" + LIVE_JS + "</body></html>")
        return "".join(out)
    finally:
        con.close()


def make_handler(cfg):
    want = base64.b64encode(("%s:%s" % (cfg["dashboard_user"], cfg["dashboard_password"])).encode()).decode()

    if cfg["dashboard_password"]:
        SWITCH_TOKEN["v"] = hashlib.sha256(("switch:" + cfg["dashboard_password"]).encode()).hexdigest()[:24]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            """Pause / turn on a bot. Needs the password AND the secret from our own page."""
            if not cfg["dashboard_password"] or self.headers.get("Authorization", "") != "Basic " + want:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="Poly Desk"')
                self.end_headers()
                return
            if not (self.path.startswith("/switch") or self.path.startswith("/realmode")):
                self.send_response(404)
                self.end_headers()
                return
            n = min(int(self.headers.get("Content-Length") or 0), 4096)
            form = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"))
            if self.path.startswith("/realmode"):     # Practice / Live / Off for real money
                m = (form.get("m") or [""])[0]
                origin = self.headers.get("Origin") or ""
                host = self.headers.get("Host") or ""
                if (not hmac.compare_digest((form.get("t") or [""])[0], SWITCH_TOKEN["v"])
                        or m not in ("practice", "live", "off") or (origin and origin.split("//", 1)[-1] != host)):
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"Not allowed")
                    return
                con = db_connect(cfg["db_path"])
                try:
                    row = con.execute("SELECT v FROM status WHERE k='real_mode'").fetchone()
                    if m == "live" and (not row or row[0] != "live"):
                        # pressing Go LIVE starts a fresh bankroll: the half-stop and daily stop count from now
                        set_status(con, real_state="{}")
                    set_status(con, real_mode=m)
                    con.commit()
                finally:
                    con.close()
                log.info("dashboard: real money mode -> %s", m.upper())
                self.send_response(303)
                ref = self.headers.get("Referer") or ""
                self.send_header("Location", "/real" if ref.rstrip("/").endswith("/real") else "/")
                self.end_headers()
                return
            bot = (form.get("bot") or [""])[0]
            on = (form.get("on") or ["0"])[0] == "1"
            back = (form.get("back") or ["/"])[0]
            if not back.startswith("/") or back.startswith("//"):
                back = "/"
            origin = self.headers.get("Origin") or ""
            host = self.headers.get("Host") or ""
            if (not hmac.compare_digest((form.get("t") or [""])[0], SWITCH_TOKEN["v"]) or bot not in paper.BOTS
                    or (origin and origin.split("//", 1)[-1] != host)):
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"Not allowed")
                return
            con = db_connect(cfg["db_path"])
            try:
                row = con.execute("SELECT v FROM status WHERE k='bot_switch'").fetchone()
                sw = json.loads(row[0]) if row and row[0] else {}
                sw[bot] = on
                row = con.execute("SELECT v FROM status WHERE k='paper_enabled'").fetchone()
                en = set(json.loads(row[0])) if row and row[0] else set(cfg.get("paper_bots", []))
                (en.add if on else en.discard)(bot)
                set_status(con, bot_switch=json.dumps(sw), paper_enabled=json.dumps(sorted(en)))
                con.commit()
            finally:
                con.close()
            log.info("dashboard: %s turned %s", bot, "ON" if on else "OFF")
            self.send_response(303)
            self.send_header("Location", back)
            self.end_headers()

        def do_GET(self):
            if cfg["dashboard_password"]:
                got = self.headers.get("Authorization", "")
                if got != "Basic " + want:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Poly Desk"')
                    self.end_headers()
                    return
            if self.path.startswith("/health"):
                body, ctype = b"ok", "text/plain"
            elif self.path.startswith("/test-alert"):
                ok = alerts.send(cfg, "Poly Desk test", "If you can read this, phone alerts work! 🎉",
                                 tags="tada")
                body = ("<html><body style='font-family:sans-serif;background:#0f1115;color:#eee;padding:40px'>"
                        "<h2>%s</h2><p><a style='color:#8ab4f8' href='/'>Back to dashboard</a></p></body></html>" % (
                            "Test alert sent! Check your phone. 📱" if ok else
                            "Could not send the alert. Tell Claude.")).encode("utf-8")
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/prices"):
                try:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    body = render_prices(cfg, qs).encode("utf-8")
                except Exception as e:
                    log.exception("prices page error")
                    body = ("Prices page error: %s" % esc(e)).encode()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/bot"):
                con = db_connect(cfg["db_path"])
                try:
                    import pnl
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    body = pnl.render_bot(con, CSS, (qs.get("name") or [""])[0], luck_meter, switch_button,
                                          LIVE_JS).encode("utf-8")
                except Exception as e:
                    log.exception("bot page error")
                    body = ("Bot page error (tell Claude): %s" % esc(e)).encode()
                finally:
                    con.close()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/lab"):
                try:
                    import grade
                    sp = cfg["db_path"].replace("lab.db", "shadow.db") if cfg["db_path"].endswith("lab.db") \
                        else cfg["db_path"] + ".shadow"
                    body = grade.render(cfg["db_path"], sp, CSS, esc).encode("utf-8")
                except Exception as e:
                    log.exception("bot lab page error")
                    body = ("Bot Lab error (tell Claude): %s" % esc(e)).encode()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/edge"):
                con = db_connect(cfg["db_path"])
                try:
                    import edge
                    body = edge.render(con, CSS, "", esc, db_path=cfg["db_path"]).encode("utf-8")
                except Exception as e:
                    log.exception("edge page error")
                    body = ("Edge Finder error (tell Claude): %s" % esc(e)).encode()
                finally:
                    con.close()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/schedule"):
                con = db_connect(cfg["db_path"])
                try:
                    import schedule
                    body = schedule.render_schedule(con, CSS, LIVE_JS).encode("utf-8")
                except Exception as e:
                    log.exception("schedule page error")
                    body = ("Bet schedule error (tell Claude): %s" % esc(e)).encode()
                finally:
                    con.close()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/pnl"):
                con = db_connect(cfg["db_path"])
                try:
                    import pnl
                    body = pnl.render_pnl(con, CSS, show_all="all=1" in self.path, live_js=LIVE_JS).encode("utf-8")
                except Exception as e:
                    log.exception("pnl page error")
                    body = ("P&L page error (tell Claude): %s" % esc(e)).encode()
                finally:
                    con.close()
                ctype = "text/html; charset=utf-8"
            elif self.path.startswith("/check"):
                text = check.self_check(cfg, db_connect)
                if "text=1" in self.path:
                    body, ctype = text.encode("utf-8"), "text/plain; charset=utf-8"
                else:
                    body, ctype = render_check(text).encode("utf-8"), "text/html; charset=utf-8"
            elif self.path.startswith("/debug"):
                con = db_connect(cfg["db_path"])
                try:
                    r = con.execute("SELECT v FROM status WHERE k='samples'").fetchone()
                    r2 = con.execute("SELECT v FROM status WHERE k='debug_raw'").fetchone()
                finally:
                    con.close()
                items = json.loads(r[0]) if r else []
                raw = json.loads(r2[0]) if r2 else {}
                body = ("Raw samples for Claude. Copy ALL of this text.\n\n"
                        "== Markets with short names ==\n" + "\n\n".join(items or ["none yet"]) +
                        "".join("\n\n== %s ==\n%s" % (k, v) for k, v in raw.items())).encode()
                ctype = "text/plain; charset=utf-8"
            elif self.path.split("?")[0] in ("/real", "/bots", "/history", "/signals"):
                try:
                    body = render_dashboard(cfg, self.path.split("?")[0][1:]).encode("utf-8")
                except Exception as e:
                    log.exception("page error")
                    body = ("Page error: %s" % esc(e)).encode()
                ctype = "text/html; charset=utf-8"
            else:
                try:
                    body = render_dashboard(cfg).encode("utf-8")
                except Exception as e:
                    log.exception("dashboard error")
                    body = ("Dashboard error: %s" % esc(e)).encode()
                ctype = "text/html; charset=utf-8"
            if ctype.startswith("text/html") and b"<nav>" in body:
                body = NAV_RE.sub(NAV_HTML.encode("utf-8"), body, count=1)   # one plain-words menu on every page
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # browser closed the page early; harmless

    return Handler


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #

def cmd_check(cfg):
    api = Api(cfg)
    print("Asking Polymarket US for open markets...")
    try:
        data = api.get("/v1/markets", {"active": "true", "closed": "false", "limit": 20, "offset": 0})
    except Exception as e:
        print("Could not reach Polymarket US: %s" % e)
        sys.exit(1)
    mkts = (data or {}).get("markets") or []
    print("Got %d markets on the first page." % len(mkts))
    usable = [p for p in (parse_market(m) for m in mkts) if p]
    print("%d of them have a usable bid and ask.\n" % len(usable))
    for p in usable[:8]:
        print("  %-60s bid %4.0fc  ask %4.0fc  vol %s" % (
            p["title"][:60], p["bid"] * 100, p["ask"] * 100, "{:,.0f}".format(p["volume"])))
    if not usable and mkts:
        print("Raw first market (for debugging):")
        print(json.dumps(mkts[0], indent=2)[:3000])
    if usable:
        print("\nLooks good.")
    else:
        print("\nSomething is off - send this output to Claude.")
        sys.exit(1)


ALIVE = {"t": time.time()}


def _watchdog(limit=20 * 60):
    """If the robot makes no progress for 20 minutes (stuck waiting on something), restart it.
    The service starts it again 10 seconds later, so a hang can never last for hours."""
    while True:
        time.sleep(60)
        if time.time() - ALIVE["t"] > limit:
            log.warning("watchdog: no progress for %d min, restarting the robot", (time.time() - ALIVE["t"]) // 60)
            os._exit(5)


def cmd_run(cfg):
    import memtrim
    memtrim.setup()
    if not cfg["dashboard_password"]:
        log.warning("No dashboard password set - anyone with the address can view it.")
    server = ThreadingHTTPServer(("0.0.0.0", int(cfg["dashboard_port"])), make_handler(cfg))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log.info("dashboard on port %s", cfg["dashboard_port"])
    try:
        import booklines
        booklines.start(cfg)          # free SharpAPI closing lines for the Bot Lab
    except Exception:
        log.exception("SharpAPI helper did not start")
    lab = Lab(cfg)
    ALIVE["t"] = time.time()
    threading.Thread(target=_watchdog, daemon=True).start()
    try:
        alerts.start(HERE, cfg, db_connect, iso)
    except Exception:
        log.exception("phone alerts could not start")
    lab.run_forever()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    check.install()
    cfg = load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "check":
        cmd_check(cfg)
    elif cmd == "run":
        cmd_run(cfg)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
