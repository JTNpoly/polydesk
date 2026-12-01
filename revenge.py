"""
Revenge Bot data: past results and upcoming games from ESPN's free public scoreboard.

Idea: when two teams meet again this season and one of them LOST BIG last time,
fans and markets tend to over-trust that last result, so the team that got
beaten may be priced too cheap. The Revenge Bot bets on that team.

ESPN scoreboard (no key): site.api.espn.com/apis/site/v2/sports/<sport>/<league>/scoreboard?dates=YYYYMMDD
Past games are saved in the database, so a restart never re-downloads them.
"""

import json
import logging
import time
import urllib.request
from datetime import datetime, timedelta, timezone

log = logging.getLogger("polydesk")

BASE = "https://site.api.espn.com/apis/site/v2/sports/%s/%s/scoreboard?dates=%s&limit=300"
# (sport path, league, short name, "lost big" margin)
LEAGUES = [("basketball", "nba", "NBA", 10), ("hockey", "nhl", "NHL", 2), ("football", "nfl", "NFL", 10)]

SCHEMA = """
CREATE TABLE IF NOT EXISTS espn_games (
    id TEXT PRIMARY KEY, league TEXT, start REAL, season_type INTEGER,
    home TEXT, away TEXT, home_score REAL, away_score REAL, done INTEGER
);
CREATE INDEX IF NOT EXISTS espn_pair ON espn_games(league, start);
CREATE TABLE IF NOT EXISTS espn_days (league TEXT, day TEXT, fetched REAL, PRIMARY KEY (league, day));
"""


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def parse_scoreboard(league, data):
    """ESPN scoreboard JSON -> list of game dicts."""
    out = []
    for ev in (data or {}).get("events") or []:
        try:
            comp = (ev.get("competitions") or [{}])[0]
            teams = {c.get("homeAway"): c for c in comp.get("competitors") or []}
            home, away = teams.get("home"), teams.get("away")
            if not home or not away:
                continue
            st = (ev.get("status") or comp.get("status") or {}).get("type") or {}
            season_type = ((ev.get("season") or {}).get("type"))
            out.append({
                "id": "%s:%s" % (league, ev.get("id")),
                "league": league,
                "start": _ts(ev.get("date") or comp.get("date")),
                "season_type": int(season_type) if season_type is not None else 2,
                "home": (home.get("team") or {}).get("displayName") or "",
                "away": (away.get("team") or {}).get("displayName") or "",
                "home_score": float(home.get("score") or 0) if st.get("completed") else None,
                "away_score": float(away.get("score") or 0) if st.get("completed") else None,
                "done": 1 if st.get("completed") else 0,
            })
        except (TypeError, ValueError, AttributeError):
            continue
    return [g for g in out if g["start"] and g["home"] and g["away"]]


class Rematches:
    def __init__(self, cfg, con, fetch=None):
        self.cfg = cfg
        self.con = con
        self.con.executescript(SCHEMA)
        self.fetch = fetch or self._get
        self.error = ""
        self.calls = 0

    def _get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 polydesk/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    def _save(self, games):
        for g in games:
            self.con.execute("INSERT OR REPLACE INTO espn_games VALUES (?,?,?,?,?,?,?,?,?)",
                             (g["id"], g["league"], g["start"], g["season_type"], g["home"], g["away"],
                              g["home_score"], g["away_score"], g["done"]))

    def step(self, t):
        """
        A few ESPN calls per scan: first fill in the season's past days (once, then saved),
        then keep today and the next 3 days fresh (every 30 minutes).
        """
        budget = self.cfg.get("revenge_calls_per_scan", 8)
        today = datetime.fromtimestamp(t, timezone.utc).date()
        back = self.cfg.get("revenge_lookback_days", 120)
        todo = []
        for sport, league, short, _m in LEAGUES:
            if short not in self.cfg.get("revenge_leagues", ["NBA", "NHL", "NFL"]):
                continue
            for i in range(-1, 4):                         # yesterday .. 3 days ahead: refresh often
                day = today + timedelta(days=i)
                row = self.con.execute("SELECT fetched FROM espn_days WHERE league=? AND day=?",
                                       (short, day.isoformat())).fetchone()
                if not row or t - row[0] > 1800:
                    todo.append((0, sport, league, short, day))
            for i in range(2, back + 1):                   # older days: only once
                day = today - timedelta(days=i)
                if not self.con.execute("SELECT 1 FROM espn_days WHERE league=? AND day=?",
                                        (short, day.isoformat())).fetchone():
                    todo.append((1, sport, league, short, day))
        todo.sort(key=lambda x: (x[0], -x[4].toordinal() if x[0] else x[4].toordinal()))
        for _prio, sport, league, short, day in todo[:budget]:
            try:
                data = self.fetch(BASE % (sport, league, day.strftime("%Y%m%d")))
                self.calls += 1
                self._save(parse_scoreboard(short, data))
                self.con.execute("INSERT OR REPLACE INTO espn_days VALUES (?,?,?)", (short, day.isoformat(), t))
                self.error = ""
            except Exception as e:
                self.error = "couldn't read ESPN scores: %s" % e
                log.info("Revenge Bot: %s", self.error)
                break

    def last_meeting(self, league, a, b, before):
        """Most recent finished regular/post-season game between teams a and b before `before`."""
        return self.con.execute(
            "SELECT * FROM espn_games WHERE league=? AND done=1 AND season_type IN (2,3) AND start < ? "
            "AND ((home=? AND away=?) OR (home=? AND away=?)) ORDER BY start DESC LIMIT 1",
            (league, before, a, b, b, a)).fetchone()

    def revenge_games(self, t):
        """
        Upcoming games (2 hours to 3 days away) where one team lost big to the other last time.
        Returns games in the Sportsbook Picker's format (so the same Polymarket matcher works),
        each with a 'revenge' dict.
        """
        margins = {short: m for _s, _l, short, m in LEAGUES}
        out = []
        rows = self.con.execute(
            "SELECT * FROM espn_games WHERE done=0 AND start > ? AND start < ? AND season_type IN (2,3)",
            (t + self.cfg.get("revenge_min_hours_before", 2) * 3600, t + 3 * 86400)).fetchall()
        for g in rows:
            last = self.last_meeting(g["league"], g["home"], g["away"], g["start"] - 3600)
            if not last:
                continue
            diff = (last["home_score"] or 0) - (last["away_score"] or 0)
            if abs(diff) < margins.get(g["league"], 10):
                continue
            loser = last["away"] if diff > 0 else last["home"]
            winner = last["home"] if diff > 0 else last["away"]
            out.append({"sport": g["league"], "home": g["home"], "away": g["away"], "start": g["start"],
                        "fair": {g["home"]: 0.5, g["away"]: 0.5}, "books": [], "fetched": t,
                        "revenge": {"team": loser, "beat_by": winner, "margin": abs(diff),
                                    "score": "%d-%d" % (max(last["home_score"], last["away_score"]),
                                                        min(last["home_score"], last["away_score"])),
                                    "when": datetime.fromtimestamp(last["start"], timezone.utc).strftime("%b %-d")}})
        return out

    def status(self, t):
        n_done = self.con.execute("SELECT COUNT(*) FROM espn_games WHERE done=1").fetchone()[0]
        n_days = self.con.execute("SELECT COUNT(*) FROM espn_days").fetchone()[0]
        return {"games": n_done, "days": n_days, "error": self.error}
