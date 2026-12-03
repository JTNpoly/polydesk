"""
Sportsbook Picker for Poly Desk.

Big sportsbooks (especially Pinnacle) are run by very sharp people. This module
reads their odds for upcoming games from The Odds API, removes the bookmaker's
cut ("vig") to get a fair chance for each team, and finds Polymarket US markets
for the same game. When Polymarket sells a team clearly cheaper than the fair
chance (after the fee), the "Sharp Picker" bot buys it and holds to the result.

Free plan: 500 credits a month. Each refresh of one sport costs 1 credit, so we
refresh a couple of sports a few times a day and stop when credits run low.

The key is NEVER stored in the code: it lives in odds_api_key.txt on the server
(or "odds_api_key" in config.local.json).
"""

import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime

log = logging.getLogger("polydesk")

BASE = "https://api.the-odds-api.com/v4"
# Sharpest first. Up to 10 bookmakers cost the same as 1.
BOOKS = ["pinnacle", "betonlineag", "lowvig", "draftkings", "fanduel", "betmgm", "williamhill_us",
         "betrivers", "bovada", "betfair_ex_eu"]

# Not a plain "who wins the game" market
NOT_MONEYLINE = re.compile(r"(spread|total|over|under|points|handicap|margin|\bby\b|1st|first|2nd|second|"
                           r"cover|reach|score|record|assists|rebounds|three|yards|touchdown|td|"
                           r"third|fourth|3rd|4th|overtime|\bot\b|exact|both|"
                           r"cricket|rugby|lacrosse|volleyball|handball|ebasketball|efootball|ehockey|esoccer|ebattles|esports|e-sports|\bnba ?2k|\bmadden|"
                           r"\(\w{3,}\) vs\.? [^()\-]+\(\w{3,}\)|"
                           r"half|quarter|period|inning|\+\d|-\d|\d\.5|mvp|season|champion|playoff|division|"
                           r"conference|super bowl|finals|series|draft|award|wins?\s+\d)", re.I)


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def nick(team):
    """'Kansas City Chiefs' -> 'chiefs'; 'Portland Trail Blazers' -> 'blazers'."""
    words = re.findall(r"[a-z0-9]+", (team or "").lower())
    return words[-1] if words else ""


def keys_for(game, team):
    """Words that name this team in a title: its nickname, plus the school name for college teams."""
    ks = [nick(team)]
    for a in (game.get("aliases") or {}).get(team) or []:
        a = (a or "").lower().strip()
        if len(a) >= 3 and a not in ks:
            ks.append(a)
    return [k for k in ks if k]


def has_word(text, word):
    return bool(word) and re.search(r"\b%s\b" % re.escape(word), text) is not None


def read_key(cfg, here):
    if cfg.get("odds_api_key"):
        return str(cfg["odds_api_key"]).strip()
    path = os.path.join(here, "odds_api_key.txt")
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError:
        return None


class SharpOdds:
    def __init__(self, cfg, here):
        self.cfg = cfg
        self.here = here
        self.key = read_key(cfg, here)
        self.games = []          # [{sport, home, away, start, fair: {team: prob}, books, fetched}]
        self.last_fetch = {}     # sport -> time
        self.credits_left = None
        self.credits_used = None
        self.error = ""
        self.matches = []        # what we matched last scan, for the dashboard

    # ---- reading the sportsbooks ---------------------------------------- #
    def _get(self, path, params):
        params = dict(params, apiKey=self.key)
        url = BASE + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "polydesk/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            left = r.headers.get("x-requests-remaining")
            used = r.headers.get("x-requests-used")
            if left is not None:
                self.credits_left = float(left)
            if used is not None:
                self.credits_used = float(used)
            return json.loads(r.read().decode("utf-8"))

    def refresh(self, t):
        """Refresh each sport when it's due. Cheap to call every scan."""
        if not self.key:
            self.key = read_key(self.cfg, self.here)  # picks up a key added later, no restart needed
            if not self.key:
                return
        every = self.cfg.get("sharp_refresh_hours", 3) * 3600
        keep = self.cfg.get("sharp_min_credits_left", 25)
        for sport in self.cfg.get("sharp_sports", ["americanfootball_nfl", "basketball_nba"]):
            if t - self.last_fetch.get(sport, 0) < every:
                continue
            if self.credits_left is not None and self.credits_left <= keep:
                self.error = "free credits almost used up this month (%d left): paused until the 1st" % self.credits_left
                return
            self.last_fetch[sport] = t
            try:
                data = self._get("/sports/%s/odds" % sport, {
                    "markets": "h2h", "oddsFormat": "decimal", "bookmakers": ",".join(BOOKS)})
                self.error = ""
            except Exception as e:
                code = getattr(e, "code", None)
                self.error = ("the odds key was refused (check odds_api_key.txt)" if code in (401, 403)
                              else "couldn't read the sportsbooks: %s" % e)
                log.warning("Sportsbook Picker: %s", self.error)
                continue
            old = {(g["home"], g["away"], round(g["start"])): g["fair"] for g in self.games if g["sport"] == sport}
            new_games = self._parse(sport, data or [], t)
            for g in new_games:
                before = old.get((g["home"], g["away"], round(g["start"])))
                g["moved"] = {k: g["fair"][k] - before[k] for k in g["fair"]} if before else {}
            self.games = [g for g in self.games if g["sport"] != sport] + new_games
            log.info("Sportsbook Picker: %s, %d games, credits left %s", sport,
                     sum(1 for g in self.games if g["sport"] == sport), self.credits_left)

    def _parse(self, sport, data, t):
        out = []
        for ev in data:
            home, away = ev.get("home_team"), ev.get("away_team")
            start = parse_ts(ev.get("commence_time"))
            if not home or not away or not start or start < t:
                continue
            fair, used = None, []
            per_book = []
            for bk in ev.get("bookmakers") or []:
                for mk in bk.get("markets") or []:
                    if mk.get("key") != "h2h":
                        continue
                    prices = {o.get("name"): o.get("price") for o in mk.get("outcomes") or []}
                    if set(prices) != {home, away} or not all(p and p > 1 for p in prices.values()):
                        continue  # skip books with a draw option or broken prices
                    raw = {k: 1.0 / v for k, v in prices.items()}
                    total = sum(raw.values())
                    per_book.append((bk.get("key"), {k: v / total for k, v in raw.items()}))  # vig removed
            if not per_book:
                continue
            sharp = [b for b in per_book if b[0] == "pinnacle"]
            if sharp:   # Pinnacle is the sharpest: trust it alone
                fair, used = sharp[0][1], ["pinnacle"]
            else:       # otherwise average the books we have (needs at least 3)
                if len(per_book) < 3:
                    continue
                fair = {k: sum(b[1][k] for b in per_book) / len(per_book) for k in (home, away)}
                used = [b[0] for b in per_book]
            out.append({"sport": sport, "home": home, "away": away, "start": start,
                        "fair": fair, "books": used, "fetched": t})
        return out

    # ---- finding the same game on Polymarket US ------------------------- #
    def match(self, current, full_title, t):
        """
        Returns [(slug, team, fair_prob, game, fresh)] for plain 'who wins the game' markets.
        fresh = the sportsbook odds are recent enough to bet on.
        """
        fresh_s = self.cfg.get("sharp_max_odds_age_minutes", 90) * 60
        games = [g for g in self.games if g["start"] > t + 15 * 60]
        self.near = []
        if not games:
            self.matches = []
            return []
        by_nick = {}
        for g in games:
            for team in (g["home"], g["away"]):
                for k in keys_for(g, team):
                    by_nick.setdefault(k, []).append((g, team))
        found = []
        for slug, p in current.items():
            if (p.get("category") or "").lower() != "sports":
                continue
            title = full_title(slug, p.get("title") or "")
            low = title.lower()
            teams_in = [(g, team) for n, lst in by_nick.items() if has_word(low, n) for g, team in lst]
            pairs = {}
            for g, team in teams_in:
                pairs.setdefault(id(g), (g, set()))[1].add(team)
            game = next((g for g, ts in pairs.values() if len(ts) == 2), None)
            if not game:
                continue  # doesn't mention both teams of one game
            if NOT_MONEYLINE.search(low):
                continue
            # Which team is YES?
            team, how = None, ""
            yes_side = (p.get("yes_side") or "").lower()
            if yes_side:
                named = [tm for tm in (game["home"], game["away"]) if any(has_word(yes_side, k) for k in keys_for(game, tm))]
                if len(named) == 1:
                    team, how = named[0], "YES side from Polymarket"
            if not team and " - " in low:
                subject = low.rsplit(" - ", 1)[-1]
                named = [tm for tm in (game["home"], game["away"]) if any(has_word(subject, k) for k in keys_for(game, tm))]
                if len(named) == 1:
                    team, how = named[0], "name at the end"
            if not team:
                m = re.match(r"\s*will (?:the )?(.+?) (?:beat|defeat|win (?:against|vs\.?|versus|over)) ", low)
                if m:
                    named = [tm for tm in (game["home"], game["away"]) if any(has_word(m.group(1), k) for k in keys_for(game, tm))]
                    if len(named) == 1:
                        team, how = named[0], "will X beat Y"
            if not team:
                if len(self.near) < 8:
                    self.near.append("can't tell which team YES is: %s [YES side: %s]" % (
                        title[:100], p.get("yes_side") or "none"))
                continue
            start = parse_ts(p.get("game_start"))
            end = parse_ts(p.get("end"))
            if start and abs(start - game["start"]) > 8 * 3600:
                if len(self.near) < 8:
                    self.near.append("different game time: " + title[:120])
                continue
            if not start and not (end and game["start"] - 3600 <= end <= game["start"] + 3 * 86400):
                continue
            found.append((slug, team, game["fair"][team], "%s @ %s" % (game["away"], game["home"]),
                          t - game["fetched"] <= fresh_s, (game.get("moved") or {}).get(team, 0.0)))
        self.matches = found
        return found

    def save(self):
        """Everything worth keeping across a restart (no key: that stays in its own file)."""
        return json.dumps({"games": self.games, "last_fetch": self.last_fetch,
                           "credits_left": self.credits_left, "credits_used": self.credits_used})

    def load(self, text, t):
        try:
            d = json.loads(text)
        except (TypeError, ValueError):
            return
        self.games = [g for g in d.get("games", []) if g.get("start", 0) > t - 6 * 3600]
        self.last_fetch = d.get("last_fetch") or {}
        self.credits_left = d.get("credits_left")
        self.credits_used = d.get("credits_used")

    def status(self):
        return {"has_key": bool(self.key), "credits_left": self.credits_left, "error": self.error,
                "games": len(self.games), "matched": len(self.matches),
                "near_misses": getattr(self, "near", [])[:8],
                "last_fetch": max(self.last_fetch.values()) if self.last_fetch else None}
