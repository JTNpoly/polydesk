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
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

log = logging.getLogger("polydesk")

BASE = "https://site.api.espn.com/apis/site/v2/sports/%s/%s/scoreboard?dates=%s&limit=400%s"
# (sport path, league, short name, "lost big" margin, days of season to look back, extra query)
LEAGUES = [("basketball", "nba", "NBA", 8, 60, ""),
           ("hockey", "nhl", "NHL", 2, 70, ""),
           ("football", "nfl", "NFL", 8, 100, ""),
           ("basketball", "mens-college-basketball", "NCAAB", 8, 35, "&groups=50"),   # all Division I
           ("football", "college-football", "NCAAF", 8, 100, "&groups=80")]           # all FBS
COLLEGE = ("NCAAB", "NCAAF")

SCHEMA = """
CREATE TABLE IF NOT EXISTS espn_games (
    id TEXT PRIMARY KEY, league TEXT, start REAL, season_type INTEGER,
    home TEXT, away TEXT, home_score REAL, away_score REAL, done INTEGER
);
CREATE INDEX IF NOT EXISTS espn_pair ON espn_games(league, start);
CREATE TABLE IF NOT EXISTS espn_days (league TEXT, day TEXT, fetched REAL, PRIMARY KEY (league, day));
CREATE TABLE IF NOT EXISTS espn_box (game_id TEXT, team TEXT, yards REAL, PRIMARY KEY (game_id, team));
CREATE TABLE IF NOT EXISTS espn_flags (k TEXT PRIMARY KEY);
"""
SUMMARY = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary?event=%s"
EXTRA_COLS = ["home_ml REAL", "away_ml REAL", "odds_ts REAL", "home_loc TEXT", "away_loc TEXT",
              "live_home REAL", "live_away REAL", "status_text TEXT"]


def american_to_prob(x):
    """-150 -> 0.60, +130 -> 0.435 (still includes the bookmaker's cut)."""
    try:
        v = str(x).strip().upper()
        if v in ("EVEN", "EV", "PK"):
            return 0.5
        v = float(v.replace("+", ""))
    except (TypeError, ValueError):
        return None
    if v == 0:
        return None
    return (-v) / (-v + 100.0) if v < 0 else 100.0 / (v + 100.0)


def _moneylines(comp):
    """Home/away moneyline from ESPN's odds block (two layouts seen in the wild)."""
    for o in comp.get("odds") or []:
        h = (o.get("homeTeamOdds") or {}).get("moneyLine")
        a = (o.get("awayTeamOdds") or {}).get("moneyLine")
        if h is None or a is None:
            ml = o.get("moneyline") or {}
            pick = lambda side: ((ml.get(side) or {}).get("close") or (ml.get(side) or {}).get("current")
                                 or (ml.get(side) or {}).get("open") or {}).get("odds")
            h, a = pick("home"), pick("away")
        hp, ap = american_to_prob(h), american_to_prob(a)
        if hp and ap:
            return hp, ap
    return None, None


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
            hp, ap = _moneylines(comp)      # for finished games ESPN still shows the closing odds
            out.append({
                "home_ml": hp, "away_ml": ap,
                "home_loc": (home.get("team") or {}).get("location") or "",
                "away_loc": (away.get("team") or {}).get("location") or "",
                "id": "%s:%s" % (league, ev.get("id")),
                "league": league,
                "start": _ts(ev.get("date") or comp.get("date")),
                "season_type": int(season_type) if season_type is not None else 2,
                "home": (home.get("team") or {}).get("displayName") or "",
                "away": (away.get("team") or {}).get("displayName") or "",
                "home_score": float(home.get("score") or 0) if st.get("completed") else None,
                "away_score": float(away.get("score") or 0) if st.get("completed") else None,
                "done": 1 if st.get("completed") else 0,
                # the score as it is right now (also during the game) and ESPN's clock text, e.g. "Q3 5:21"
                "live_home": float(home["score"]) if st.get("state") in ("in", "post") and home.get("score") not in (None, "") else None,
                "live_away": float(away["score"]) if st.get("state") in ("in", "post") and away.get("score") not in (None, "") else None,
                "status_text": (st.get("shortDetail") or st.get("detail") or "") if st.get("state") in ("in", "post") else "",
            })
        except (TypeError, ValueError, AttributeError):
            continue
    return [g for g in out if g["start"] and g["home"] and g["away"]]


class Rematches:
    def __init__(self, cfg, con, fetch=None):
        self.cfg = cfg
        self.con = con
        self.con.executescript(SCHEMA)
        have = {r[1] for r in self.con.execute("PRAGMA table_info(espn_games)")}
        for col in EXTRA_COLS:
            if col.split()[0] not in have:
                self.con.execute("ALTER TABLE espn_games ADD COLUMN " + col)
        self.fetch = fetch or self._get
        self.error = ""
        if not self.con.execute("SELECT 1 FROM espn_flags WHERE k='refetch_odds'").fetchone():
            # one time: past college days were saved without closing odds - read them again (slowly)
            self.con.execute("DELETE FROM espn_days WHERE league IN ('NCAAF','NCAAB','NBA','NHL','NFL')")
            self.con.execute("INSERT INTO espn_flags VALUES ('refetch_odds')")
        self.calls = 0

    HOSTS = ["site.api.espn.com", "site.web.api.espn.com"]   # same data, two doors

    def _get(self, url):
        """Try ESPN's usual door first; if it says no (403), try the other one. Remember what worked."""
        last = None
        hosts = list(self.HOSTS)
        good = getattr(self, "good_host", None)
        if good in hosts:
            hosts.remove(good)
            hosts.insert(0, good)
        for host in hosts:
            try:
                data = self._get_one(url.replace("site.api.espn.com", host))
                self.good_host = host
                return data
            except urllib.error.HTTPError as e:
                last = e
                if e.code not in (403, 429):
                    raise
        raise last

    def _get_one(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                                                   "(KHTML, like Gecko) Version/17.0 Safari/605.1.15",
                                                   "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    def _save(self, games, t):
        for g in games:
            self.con.execute(
                "INSERT INTO espn_games (id, league, start, season_type, home, away, home_score, "
                "away_score, done, home_ml, away_ml, odds_ts, home_loc, away_loc, live_home, live_away, status_text) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET start=excluded.start, season_type=excluded.season_type, "
                "home=excluded.home, away=excluded.away, home_score=excluded.home_score, "
                "away_score=excluded.away_score, done=excluded.done, "
                "home_ml=COALESCE(excluded.home_ml, espn_games.home_ml), "
                "away_ml=COALESCE(excluded.away_ml, espn_games.away_ml), "
                "odds_ts=COALESCE(excluded.odds_ts, espn_games.odds_ts), home_loc=excluded.home_loc, "
                "away_loc=excluded.away_loc, live_home=excluded.live_home, live_away=excluded.live_away, "
                "status_text=excluded.status_text",
                (g["id"], g["league"], g["start"], g["season_type"], g["home"], g["away"], g["home_score"],
                 g["away_score"], g["done"], g.get("home_ml"), g.get("away_ml"),
                 t if g.get("home_ml") else None, g.get("home_loc"), g.get("away_loc"),
                 g.get("live_home"), g.get("live_away"), g.get("status_text") or ""))

    def _boxes(self, t, n):
        rows = self.con.execute(
            "SELECT g.id FROM espn_games g WHERE g.league='NCAAF' AND g.done=1 AND g.start < ? "
            "AND NOT EXISTS (SELECT 1 FROM espn_box b WHERE b.game_id = g.id) ORDER BY g.start DESC LIMIT ?",
            (t - 6 * 3600, n)).fetchall()
        for (gid,) in rows:
            try:
                data = self.fetch(SUMMARY % gid.split(":", 1)[1])
                self.calls += 1
                saved = 0
                for tm in ((data or {}).get("boxscore") or {}).get("teams") or []:
                    name = (tm.get("team") or {}).get("displayName") or ""
                    yards = None
                    for st in tm.get("statistics") or []:
                        if st.get("name") == "totalYards":
                            try:
                                yards = float(str(st.get("displayValue")).replace(",", ""))
                            except (TypeError, ValueError):
                                yards = None
                    if name and yards is not None:
                        self.con.execute("INSERT OR REPLACE INTO espn_box VALUES (?,?,?)", (gid, name, yards))
                        saved += 1
                if not saved:    # no box score: remember so we don't ask again
                    self.con.execute("INSERT OR REPLACE INTO espn_box VALUES (?,?,NULL)", (gid, ""))
            except Exception as e:
                self.error = "couldn't read ESPN box score: %s (resting 20 min)" % e
                self.blocked_until = t + 20 * 60
                return

    def _live(self, league, t):
        """Is a game in this league going on right now (started, not finished)?"""
        return bool(self.con.execute(
            "SELECT 1 FROM espn_games WHERE league=? AND done=0 AND start<=? AND start>?",
            (league, t, t - 5 * 3600)).fetchone())

    def step(self, t):
        """
        A few ESPN calls per scan: first fill in the season's past days (once, then saved),
        then keep today and the next 3 days fresh (every 30 minutes).
        """
        if t < getattr(self, "blocked_until", 0):
            return       # ESPN said no recently: give it a rest instead of knocking again and again
        budget = self.cfg.get("revenge_calls_per_scan", 8)
        today = datetime.fromtimestamp(t, timezone.utc).date()
        todo = []
        for sport, league, short, _m, back, extra in LEAGUES:
            if short not in self.cfg.get("espn_leagues", ["NBA", "NHL", "NFL", "NCAAB", "NCAAF"]):
                continue
            back = min(back, self.cfg.get("revenge_lookback_days", back))
            for i in range(-1, 6):                         # yesterday .. 5 days ahead: refresh often
                day = today + timedelta(days=i)
                row = self.con.execute("SELECT fetched FROM espn_days WHERE league=? AND day=?",
                                       (short, day.isoformat())).fetchone()
                if i == 0:   # today: fast only while a game in this league is being played
                    fresh = (self.cfg.get("espn_live_seconds", 300) if self._live(short, t)
                             else self.cfg.get("espn_idle_seconds", 1800))
                elif i < 0:
                    fresh = 3 * 3600   # yesterday: only late finals left to catch
                else:
                    fresh = 3600       # coming days: hourly is enough (odds count as fresh for 75 min)
                if not row or t - row[0] > fresh:
                    todo.append((0, sport, league, short, day, extra))
            for i in range(2, back + 1):                   # older days: only once
                day = today - timedelta(days=i)
                if not self.con.execute("SELECT 1 FROM espn_days WHERE league=? AND day=?",
                                        (short, day.isoformat())).fetchone():
                    todo.append((1, sport, league, short, day, extra))
        todo.sort(key=lambda x: (x[0], -x[4].toordinal() if x[0] else x[4].toordinal()))
        if len(todo) < budget:          # spare calls this scan: a couple of football box scores (for yards)
            self._boxes(t, min(2, budget - len(todo)))
        for _prio, sport, league, short, day, extra in todo[:budget]:
            try:
                data = self.fetch(BASE % (sport, league, day.strftime("%Y%m%d"), extra))
                self.calls += 1
                self._save(parse_scoreboard(short, data), t)
                self.con.execute("INSERT OR REPLACE INTO espn_days VALUES (?,?,?)", (short, day.isoformat(), t))
                self.error = ""
                self.last_ok = t
            except Exception as e:
                self.error = "couldn't read ESPN scores: %s (resting 20 min, games already saved still work)" % e
                log.info("Revenge Bot: %s", self.error)
                self.blocked_until = t + 20 * 60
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
        margins = {lg[2]: lg[3] for lg in LEAGUES}
        out = []
        rows = self.con.execute(
            "SELECT * FROM espn_games WHERE done=0 AND start > ? AND start < ? AND season_type IN (2,3)",
            (t + self.cfg.get("revenge_min_hours_before", 2) * 3600, t + self.cfg.get("espn_max_days", 5) * 86400)).fetchall()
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
                        "aliases": self._aliases(g),
                        "revenge": {"team": loser, "beat_by": winner, "margin": abs(diff),
                                    "score": "%d-%d" % (max(last["home_score"], last["away_score"]),
                                                        min(last["home_score"], last["away_score"])),
                                    "when": datetime.fromtimestamp(last["start"], timezone.utc).strftime("%b %-d")}})
        return out

    def _aliases(self, g):
        """College teams are often written by school ("Duke"), not nickname ("Blue Devils")."""
        if g["league"] not in COLLEGE:
            return {}
        return {g["home"]: [g["home_loc"]] if g["home_loc"] else [], g["away"]: [g["away_loc"]] if g["away_loc"] else []}

    def odds_games(self, t):
        """Upcoming games with fresh sportsbook odds, as fair chances (bookmaker's cut removed)."""
        out = []
        for g in self.con.execute(
                "SELECT * FROM espn_games WHERE done=0 AND start > ? AND start < ? AND home_ml IS NOT NULL "
                "AND away_ml IS NOT NULL AND odds_ts > ?",
                (t + 30 * 60, t + self.cfg.get("espn_max_days", 5) * 86400,
                 t - self.cfg.get("espn_odds_max_age_minutes", 75) * 60)).fetchall():
            tot = g["home_ml"] + g["away_ml"]
            if not (0.95 < tot < 1.25):
                continue   # odds look broken
            out.append({"sport": g["league"], "home": g["home"], "away": g["away"], "start": g["start"],
                        "fair": {g["home"]: g["home_ml"] / tot, g["away"]: g["away_ml"] / tot},
                        "books": ["espn"], "fetched": t, "aliases": self._aliases(g)})
        return out

    def status(self, t):
        n_done = self.con.execute("SELECT COUNT(*) FROM espn_games WHERE done=1").fetchone()[0]
        n_days = self.con.execute("SELECT COUNT(*) FROM espn_days").fetchone()[0]
        n_odds = self.con.execute("SELECT COUNT(*) FROM espn_games WHERE done=0 AND odds_ts > ?",
                                  (t - 75 * 60,)).fetchone()[0]
        live = self.con.execute("SELECT COUNT(*) FROM espn_games WHERE done=0 AND live_home IS NOT NULL "
                                "AND start > ?", (t - 6 * 3600,)).fetchone()[0]
        return {"games": n_done, "days": n_days, "with_odds": n_odds, "error": self.error,
                "last_ok": getattr(self, "last_ok", 0), "live_scores": live,
                "resting_until": getattr(self, "blocked_until", 0)}
