"""
Four bots built on the ESPN games the robot already saves (scores + sportsbook odds):

  CFB Dog Bot         Jack's hunch: college football underdog +300 or shorter, offense top 25 (points/game),
                      defense top 50 (points allowed/game). Yards ranks too once enough box scores are in.
  CBB Home Value Bot  college basketball: the home team is rated better (homemade KenPom-style margin rating,
                      home court taken out) but the sportsbooks have it as the underdog or close to a coin flip.
  Injury News Bot     the sportsbooks move a team 5+ points within 8 hours of the game (usually injury or
                      lineup news): bet that team on Polymarket while its price still lags.
  Fade the Public Bot a favorite is priced 5c+ above the sportsbooks' fair chance within 8 hours of the game:
                      bet the other side (the crowd pushed the popular team too far).

Each returns games in the Sportsbook Picker's format so the same Polymarket matcher finds the markets,
plus a 'pick' per bot: which team to back, the most to pay, and a plain-English reason.
"""
import json
import time
from collections import defaultdict

import hunches
import torvik

SOON = 8 * 3600


class Picks:
    def __init__(self, con, rematches, cfg):
        self.con = con
        self.rem = rematches
        self.cfg = cfg
        self.prev = {}       # game id -> (home fair, odds_ts) last seen
        self.moves = {}      # game id -> (team, old fair, new fair, when)
        self._ratings = {"t": 0}

    # ---- ratings (rebuilt every 30 min) ------------------------------------ #
    def ratings(self, t):
        if t - self._ratings["t"] < 1800:
            return self._ratings
        cfb = defaultdict(lambda: [0, 0.0, 0.0])
        season = hunches._season(t)
        for home, away, hs, as_, start in self.con.execute(
                "SELECT home, away, home_score, away_score, start FROM espn_games WHERE league='NCAAF' AND done=1 "
                "AND home_score IS NOT NULL AND start > ?", (t - 200 * 86400,)):
            if hunches._season(start) != season:
                continue
            for team, pf, pa in ((home, hs, as_), (away, as_, hs)):
                cfb[team][0] += 1
                cfb[team][1] += pf
                cfb[team][2] += pa
        off, dfn = hunches._ranks(cfb)
        cbb = defaultdict(lambda: [0, 0.0])
        cseason = hunches._cbb_season(t)
        for home, away, hs, as_, start in self.con.execute(
                "SELECT home, away, home_score, away_score, start FROM espn_games WHERE league='NCAAB' AND done=1 "
                "AND home_score IS NOT NULL AND start > ?", (t - 200 * 86400,)):
            if hunches._cbb_season(start) != cseason:
                continue
            for team, m in ((home, (hs - as_) - 3.5), (away, (as_ - hs) + 3.5)):
                cbb[team][0] += 1
                cbb[team][1] += m
        rating = {tm: v[1] / v[0] for tm, v in cbb.items() if v[0] >= 5}
        self._ratings = {"t": t, "off": off, "def": dfn, "cbb": rating}
        return self._ratings

    def _game(self, g, t, fair_home):
        fh = fair_home
        return {"sport": g["league"], "home": g["home"], "away": g["away"], "start": g["start"],
                "fair": {g["home"]: fh, g["away"]: 1 - fh}, "books": ["espn"], "fetched": t,
                "aliases": self.rem._aliases(g)}

    # ---- the four pickers --------------------------------------------------- #
    def select(self, t):
        """Returns (games, picks): picks[bot][game_label] = {"team", "max_px", "why"}."""
        r = self.ratings(t)
        torvik.refresh()
        try:
            self.con.execute("INSERT OR REPLACE INTO status VALUES ('torvik', ?)", (json.dumps(torvik.status()),))
        except Exception:
            pass
        games, picks = {}, defaultdict(dict)
        rows = self.con.execute(
            "SELECT * FROM espn_games WHERE done=0 AND start > ? AND start < ? AND home_ml IS NOT NULL "
            "AND away_ml IS NOT NULL", (t + 30 * 60, t + 5 * 86400)).fetchall()
        for g in rows:
            tot = g["home_ml"] + g["away_ml"]
            if not (0.95 < tot < 1.25):
                continue
            fh = g["home_ml"] / tot                    # fair chance, bookmaker's cut removed
            label = "%s @ %s" % (g["away"], g["home"])
            fresh = g["odds_ts"] and t - g["odds_ts"] < 75 * 60
            soon = g["start"] - t < SOON

            # Injury News: remember the line, notice big moves close to the game
            prev = self.prev.get(g["id"])
            if fresh and (not prev or prev[1] != g["odds_ts"]):
                if prev and soon and abs(fh - prev[0]) >= 0.05:
                    up = g["home"] if fh > prev[0] else g["away"]
                    old = prev[0] if up == g["home"] else 1 - prev[0]
                    new = fh if up == g["home"] else 1 - fh
                    self.moves[g["id"]] = (up, old, new, t)
                self.prev[g["id"]] = (fh, g["odds_ts"])
            mv = self.moves.get(g["id"])
            if mv and fresh and t - mv[3] < 2 * 3600:
                team, old, new, _ = mv
                picks["Injury News Bot"][label] = {
                    "team": team, "max_px": new - 0.03,
                    "why": "sportsbooks moved %s from %.0f%% to %.0f%% close to the game (news?); Polymarket "
                           "hasn't caught up" % (team, old * 100, new * 100)}
                games[label] = self._game(g, t, fh)

            # Fade the Public: favorite priced 5c+ above fair -> back the underdog (checked on Polymarket price)
            if fresh and soon:
                dog = g["home"] if fh < 0.5 else g["away"]
                fav = g["away"] if dog == g["home"] else g["home"]
                dfair = fh if dog == g["home"] else 1 - fh
                picks["Fade the Public Bot"][label] = {
                    "team": dog, "max_px": dfair - 0.05, "min_px": 0.10,
                    "why": "crowd pushed %s too far: sportsbooks give %s %.0f%%, Polymarket has it 5c+ cheaper" % (
                        fav, dog, dfair * 100)}
                games[label] = self._game(g, t, fh)

            # CFB Dog Bot: Jack's rule
            if g["league"] == "NCAAF" and fresh:
                dog = g["home"] if fh < 0.5 else g["away"]
                raw = g["home_ml"] if dog == g["home"] else g["away_ml"]      # book's chance incl. cut
                o, d = r["off"].get(dog), r["def"].get(dog)
                if raw >= 0.25 and o and d and o <= 25 and d <= 50:
                    dfair = fh if dog == g["home"] else 1 - fh
                    picks["CFB Dog Bot"][label] = {
                        "team": dog, "max_px": min(0.55, dfair + 0.02), "min_px": 0.20,
                        "why": "%s: underdog (%.0f%% at the books), offense #%d, defense #%d (points per game)" % (
                            dog, dfair * 100, o, d)}
                    games[label] = self._game(g, t, fh)

            # CBB Home Value Bot: home team rated better, but books have it as an underdog / coin flip.
            # Uses Bart Torvik's T-Rank when it can be read (free add-on), else the homemade rating.
            if g["league"] == "NCAAB" and fresh:
                th = torvik.margin(g["home"], g["home_loc"])
                ta = torvik.margin(g["away"], g["away_loc"])
                src = "T-Rank"
                if th is not None and ta is not None:
                    rh, ra = th + 3.5, ta            # T-Rank margins are neutral-court: add home court
                else:
                    rh, ra, src = r["cbb"].get(g["home"]), r["cbb"].get(g["away"]), "homemade rating"
                if rh is not None and ra is not None and rh > ra and fh < 0.55:
                    picks["CBB Home Value Bot"][label] = {
                        "team": g["home"], "max_px": min(0.58, fh + 0.03), "min_px": 0.15,
                        "why": "%s at home rated %.1f pts better than %s (%s), but books give it only %.0f%%" % (
                            g["home"], rh - ra, g["away"], src, fh * 100)}
                    games[label] = self._game(g, t, fh)
        # forget old line memory
        for gid in [k for k, v in self.moves.items() if t - v[3] > 6 * 3600]:
            del self.moves[gid]
        if len(self.prev) > 5000:
            self.prev.clear()
        return list(games.values()), picks
