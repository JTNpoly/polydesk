"""
Free add-on: SharpAPI (free plan: DraftKings + FanDuel, pre-game odds, 60s delay, 12 requests a minute).
Covers NBA, college hoops, NFL, college football, NHL, plus soccer, UFC/MMA, tennis and rugby leagues the
free plan offers. A background helper saves each game's moneyline from both books into books.db every 10 minutes until the
game starts. The last price saved before the start = the "closing line" the pros grade bets against.
The Bot Lab uses it to ask: did each bot buy cheaper than what the sportsbooks thought was fair?
The key lives only in sharpapi_key.txt on the server (never in GitHub, never in the chat).
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("polydesk")
HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "sharpapi_key.txt")
BASE = "https://api.sharpapi.io/api/v1"
WANTED = {"nba": "NBA", "ncaab": "College basketball", "ncaamb": "College basketball", "cbb": "College basketball",
          "nfl": "NFL", "ncaaf": "College football", "cfb": "College football", "nhl": "NHL"}
FALLBACK = ["nba", "ncaab", "nfl", "ncaaf", "nhl", "ufc", "epl", "mls", "ucl", "atp", "wta"]
EVERY = 600            # one sweep every 10 minutes
GAP = 6                # 6 s between calls = 10 a minute, under the free 12
STATE = {"ok": False, "error": "not started", "last": 0, "rows": 0, "calls": 0, "leagues": [], "since": 0}


def db_path(cfg):
    return os.path.join(os.path.dirname(os.path.abspath(cfg["db_path"])), "books.db")


def _key():
    try:
        with open(KEY_FILE) as f:
            k = f.read().strip()
        return k if k.startswith("sk_") else None
    except Exception:
        return None


def _get(key, path, params=None):
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-API-Key": key, "User-Agent": "PolyDesk/1.0",
                                               "Accept": "application/json"})
    STATE["calls"] += 1
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _ts(x):
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return x / 1000 if x > 1e12 else float(x)
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(x).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


EXTRA_SPORTS = ("soccer", "football_soccer", "mma", "ufc", "tennis", "rugby")
EXTRA_SLUGS = ("ufc", "mma", "epl", "mls", "laliga", "la-liga", "bundesliga", "serie", "ligue", "ucl", "champions",
               "europa", "atp", "wta", "tennis", "rugby", "premiership", "six-nations", "super-rugby", "nrl")
MAX_LEAGUES = 25


def _league_objs(obj, out):
    """Every dict that looks like a league: has a slug/id/key, maybe a sport."""
    if isinstance(obj, dict):
        slug = next((obj[k] for k in ("slug", "key", "id", "code") if isinstance(obj.get(k), str)), None)
        if slug:
            sp = obj.get("sport") or obj.get("sport_slug") or ""
            if isinstance(sp, dict):
                sp = sp.get("slug") or sp.get("name") or ""
            out.append((slug.lower(), str(sp).lower()))
        for v in obj.values():
            _league_objs(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _league_objs(v, out)


def _wanted(slug, sport):
    if slug in WANTED:
        return 0
    if any(x in sport for x in EXTRA_SPORTS) or any(x in slug for x in EXTRA_SLUGS):
        return 1
    return None


def _leagues(key):
    try:
        found = []
        _league_objs(_get(key, "/leagues"), found)
        pick = sorted({(w, sl) for sl, sp in found for w in [_wanted(sl, sp)] if w is not None})
        pick = [sl for _w, sl in pick][:MAX_LEAGUES]      # US leagues first, then soccer / UFC / tennis / rugby
        return pick or FALLBACK
    except Exception:
        return FALLBACK


def _setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS lines (
        event_id TEXT, book TEXT, league TEXT, home TEXT, away TEXT, start_ts REAL,
        side TEXT, team TEXT, prob REAL, seen_ts REAL,
        PRIMARY KEY (event_id, book, side))""")
    con.execute("CREATE INDEX IF NOT EXISTS lines_start ON lines(start_ts)")
    con.commit()


def _is_moneyline(row):
    mt = (row.get("market_type") or row.get("market_name") or "").lower()
    return "moneyline" in mt or mt in ("h2h", "ml", "winner", "match_winner")


def sweep(key, con):
    now = time.time()
    rows = 0
    if not STATE["leagues"] or now - STATE["since"] > 86400:
        STATE["leagues"], STATE["since"] = _leagues(key), now
        time.sleep(GAP)
    for lg in STATE["leagues"]:
        cursor = None
        for _page in range(8):
            params = {"league": lg, "market": "main", "is_live": "false", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            try:
                resp = _get(key, "/odds", params)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and lg == STATE["leagues"][0] and not rows:
                    raise
                break                                   # this league not on the free plan / not found: skip it
            for r in resp.get("data") or []:
                if not _is_moneyline(r) or r.get("is_live"):
                    continue
                start = _ts(r.get("event_start_time"))
                prob = r.get("odds_probability")
                if prob is None and r.get("odds_decimal"):
                    prob = 1.0 / float(r["odds_decimal"])
                side = (r.get("team_side") or "").lower()
                if not start or start <= now or prob is None or side not in ("home", "away", "draw"):
                    continue
                con.execute("INSERT OR REPLACE INTO lines VALUES (?,?,?,?,?,?,?,?,?,?)", (
                    str(r.get("event_id")), str(r.get("sportsbook")), lg, r.get("home_team"), r.get("away_team"),
                    start, side, r.get("selection"), float(prob), now))
                rows += 1
            con.commit()
            pg = resp.get("pagination") or {}
            cursor = pg.get("next_cursor")
            time.sleep(GAP)
            if not pg.get("has_more") or not cursor:
                break
    con.execute("DELETE FROM lines WHERE start_ts < ?", (now - 60 * 86400,))
    con.commit()
    return rows


def _loop(cfg):
    con = sqlite3.connect(db_path(cfg), timeout=30)
    _setup(con)
    while True:
        key = _key()
        if not key:
            STATE.update(ok=False, error="no key yet (sharpapi_key.txt)")
            time.sleep(300)
            continue
        try:
            n = sweep(key, con)
            STATE.update(ok=True, error="", last=time.time(), rows=n)
        except urllib.error.HTTPError as e:
            STATE.update(ok=False, error="SharpAPI said %s%s" % (
                e.code, " (key refused: check sharpapi_key.txt)" if e.code in (401, 403) else ""))
            time.sleep(900 if e.code == 429 else 0)
        except Exception as e:
            STATE.update(ok=False, error=str(e)[:150])
            log.info("SharpAPI: %s", e)
        time.sleep(EVERY)


def start(cfg):
    if STATE.get("started"):
        return
    STATE["started"] = True
    STATE["error"] = "first sweep running"
    threading.Thread(target=_loop, args=(cfg,), daemon=True, name="sharpapi").start()


# ---------- matching a Polymarket "who wins" bet to the books ----------
def _words(name):
    return {w for w in re.findall(r"[a-z]+", (name or "").lower()) if len(w) > 3}


def fair_price(bcon, title, team, opened_ts):
    """No-vig chance (0-1) the books gave `team` at the close, averaged over books; None if not found."""
    t = (title or "").lower()
    tw = _words(team)
    if not tw:
        return None
    rows = bcon.execute("SELECT event_id, book, home, away, side, prob FROM lines WHERE start_ts BETWEEN ? AND ?",
                        (opened_ts - 3600, opened_ts + 4 * 86400)).fetchall()
    games = {}
    for ev, book, home, away, side, prob in rows:
        games.setdefault(ev, {"home": home, "away": away, "books": {}})["books"].setdefault(book, {})[side] = prob
    for g in games.values():
        hw, aw = _words(g["home"]), _words(g["away"])
        if not (hw & set(re.findall(r"[a-z]+", t)) and aw & set(re.findall(r"[a-z]+", t))):
            continue                                    # both teams must be in the Polymarket title
        if tw & hw and not tw & aw:
            mine = "home"
        elif tw & aw and not tw & hw:
            mine = "away"
        else:
            continue
        # soccer has a draw: divide by all three so the vig comes out fairly
        fair = [b[mine] / sum(b.values()) for b in g["books"].values() if "home" in b and "away" in b]
        if fair:
            return sum(fair) / len(fair)
    return None


def status():
    s = dict(STATE)
    s.pop("started", None)
    return s
