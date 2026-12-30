"""
Free add-on: SharpAPI (free plan: DraftKings + FanDuel, pre-game odds, 60s delay, 12 requests a minute).
Covers every sport and league the free plan offers (no league filter). A background helper saves each game's moneyline from both books into books.db every 10 minutes until the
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
    """One SharpAPI call with a hard 40-second limit (a stuck answer must never freeze the sweep)."""
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-API-Key": key, "User-Agent": "PolyDesk/1.0",
                                               "Accept": "application/json"})
    STATE["calls"] += 1
    box = {}

    def run():
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                box["ok"] = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:      # noqa: BLE001
            box["err"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(40)
    if th.is_alive():
        raise TimeoutError("SharpAPI didn't answer within 40 seconds")
    if "err" in box:
        raise box["err"]
    return box["ok"]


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


def _setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS lines (
        event_id TEXT, book TEXT, league TEXT, home TEXT, away TEXT, start_ts REAL,
        side TEXT, team TEXT, prob REAL, seen_ts REAL,
        PRIMARY KEY (event_id, book, side))""")
    con.execute("CREATE INDEX IF NOT EXISTS lines_start ON lines(start_ts)")
    # every time a sportsbook moves a team's chance 3c+ between sweeps (for the "Books Moved" test bot)
    con.execute("""CREATE TABLE IF NOT EXISTS moves (
        event_id TEXT, book TEXT, team TEXT, old REAL, new REAL, ts REAL, start_ts REAL)""")
    con.execute("CREATE INDEX IF NOT EXISTS moves_ts ON moves(ts)")
    con.commit()


def _is_moneyline(row):
    mt = (row.get("market_type") or row.get("market_name") or "").lower()
    return "moneyline" in mt or mt in ("h2h", "ml", "winner", "match_winner")


MAX_PAGES = 60          # 60 pages x 200 rows, 6 s apart = about 6 minutes per sweep


def sweep(key, con):
    """Every sport the free plan has: page through all pre-game main lines, keep the moneylines."""
    now = time.time()
    rows = 0
    seen = set()
    cursor = None
    for page in range(MAX_PAGES):
        STATE["page"] = page + 1
        params = {"market": "main", "is_live": "false", "limit": 200, "sort": "event_start_time"}
        if cursor:
            params["cursor"] = cursor
        try:
            resp = _get(key, "/odds", params)
        except urllib.error.HTTPError as e:
            if page == 0 or e.code in (401, 403):
                raise
            break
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
            lg = str(r.get("league") or r.get("sport") or "?").lower()
            seen.add(lg)
            prev = con.execute("SELECT prob FROM lines WHERE event_id=? AND book=? AND side=?",
                               (str(r.get("event_id")), str(r.get("sportsbook")), side)).fetchone()
            if prev and side != "draw" and abs(float(prob) - prev[0]) >= 0.03:
                con.execute("INSERT INTO moves VALUES (?,?,?,?,?,?,?)", (
                    str(r.get("event_id")), str(r.get("sportsbook")), r.get("selection"), prev[0], float(prob),
                    now, start))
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
    STATE["leagues"] = sorted(seen)
    con.execute("DELETE FROM lines WHERE start_ts < ?", (now - 60 * 86400,))
    con.execute("DELETE FROM moves WHERE ts < ?", (now - 14 * 86400,))
    con.commit()
    return rows


def _loop(cfg):
    con = sqlite3.connect(db_path(cfg), timeout=30)
    _setup(con)
    while True:
        STATE["sweep_started"] = time.time()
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


_games_cache = {"t": 0, "games": []}


def _all_games(bcon):
    """Load every saved game once (cached 10 min) instead of once per bet: keeps the site fast."""
    if time.time() - _games_cache["t"] < 600 and _games_cache["games"]:
        return _games_cache["games"]
    games = {}
    for ev, book, home, away, side, prob, start, team in bcon.execute(
            "SELECT event_id, book, home, away, side, prob, start_ts, team FROM lines"):
        g = games.setdefault(ev, {"home": home, "away": away, "start": start, "books": {}, "sel": {},
                                  "hw": _words(home), "aw": _words(away)})
        g["books"].setdefault(book, {})[side] = prob
        if team and side in ("home", "away"):
            g["sel"].setdefault(side, set()).update(_words(team))   # the team name the book put on that price
    _games_cache.update(t=time.time(), games=sorted(games.values(), key=lambda g: g["start"]))
    return _games_cache["games"]


def fair_price(bcon, title, team, opened_ts):
    """No-vig chance (0-1) the books gave `team` at the close, averaged over books; None if not found."""
    tw = _words(team)
    if not tw:
        return None
    tset = set(re.findall(r"[a-z]+", (title or "").lower()))
    for g in _all_games(bcon):
        if not (opened_ts - 3600 <= g["start"] <= opened_ts + 4 * 86400):
            continue
        hw, aw = g["hw"], g["aw"]
        if not (hw & tset and aw & tset):
            continue                                    # both teams must be in the Polymarket title
        if tw & hw and not tw & aw:
            mine = "home"
        elif tw & aw and not tw & hw:
            mine = "away"
        else:
            continue
        # Dec 29 fix: trust the team name printed on the price, not the book's "home/away" label. If they
        # disagree (a book mixed up home and away), use the side whose name matches our team.
        sel = g.get("sel") or {}
        if sel.get("home") and sel.get("away"):
            if tw & sel["away"] and not tw & sel["home"]:
                mine = "away"
            elif tw & sel["home"] and not tw & sel["away"]:
                mine = "home"
            else:
                continue                                # can't tell which price is our team: skip it
        # soccer has a draw: divide by all three so the vig comes out fairly
        fair = [b[mine] / sum(b.values()) for b in g["books"].values() if "home" in b and "away" in b]
        if fair:
            if max(fair) - min(fair) > 0.08:
                continue                                # DraftKings and FanDuel disagree a lot: one is stale
            return sum(fair) / len(fair)
    return None


def status():
    s = dict(STATE)
    s.pop("started", None)
    return s


def recent_up_moves(bcon, since):
    """Teams whose sportsbook chance went UP 3c+ recently: list of (team words, how much)."""
    out = []
    for team, old, new in bcon.execute("SELECT team, old, new FROM moves WHERE ts >= ? AND new > old", (since,)):
        w = _words(team)
        if w:
            out.append((w, new - old))
    return out
