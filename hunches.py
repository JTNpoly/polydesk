"""
Jack's hunches, tested on every past game the robot saved from ESPN (scores + sportsbook moneylines).

Rule 1 - college football underdogs:
  bet the underdog when its odds are +300 or shorter (sportsbook chance 25%+),
  its offense is top 25 (points scored per game) and its defense is top 50 (points allowed per game).
Ranks only use games played BEFORE each matchup, in the same season, so the test never peeks ahead.
Payout uses the sportsbook odds ESPN saved (bookmaker's cut included), $10 per bet.
"""
import math
import time
from collections import defaultdict
from datetime import datetime, timezone

STAKE = 10.0
_cache = {"t": 0, "html": ""}


def _season(ts):
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.year if d.month >= 7 else d.year - 1      # CFB season: Aug-Jan


def _ranks(totals, min_games=4):
    """totals: team -> [games, points_for, points_against] -> (offense rank, defense rank)."""
    teams = [(t, v) for t, v in totals.items() if v[0] >= min_games]
    off = sorted(teams, key=lambda tv: -tv[1][1] / tv[1][0])
    dfn = sorted(teams, key=lambda tv: tv[1][2] / tv[1][0])
    return ({t: i + 1 for i, (t, _) in enumerate(off)}, {t: i + 1 for i, (t, _) in enumerate(dfn)})


def cfb_tests(con):
    games = con.execute(
        "SELECT start, home, away, home_score, away_score, home_ml, away_ml FROM espn_games "
        "WHERE league='NCAAF' AND done=1 AND home_score IS NOT NULL AND away_score IS NOT NULL "
        "ORDER BY start").fetchall()
    totals = defaultdict(lambda: defaultdict(lambda: [0, 0.0, 0.0]))   # season -> team -> stats
    tests = {
        "Your rule: dog +300 or shorter, offense top 25, defense top 50": [],
        "Same, but offense top 25 only": [],
        "Same, but defense top 50 only": [],
        "Every CFB underdog +300 or shorter (no filter)": [],
    }
    with_odds = 0
    day_ranks, day = None, None
    for start, home, away, hs, as_, hp, ap in games:
        season = _season(start)
        today = (season, int(start // 86400))
        if today != day:          # ranks as of the morning of this game day (only earlier games count)
            day, day_ranks = today, _ranks(totals[season])
        if hp and ap and 0 < hp < 1 and 0 < ap < 1:
            with_odds += 1
            off_r, def_r = day_ranks
            for team, p, won in ((home, hp, hs > as_), (away, ap, as_ > hs)):
                other = ap if team == home else hp
                if not (p < other and p >= 0.25):       # the underdog, +300 or shorter
                    continue
                result = STAKE * (1 / p - 1) if won else -STAKE
                o, d = off_r.get(team), def_r.get(team)
                tests["Every CFB underdog +300 or shorter (no filter)"].append((start, result, won, p))
                if o and o <= 25:
                    tests["Same, but offense top 25 only"].append((start, result, won, p))
                if d and d <= 50:
                    tests["Same, but defense top 50 only"].append((start, result, won, p))
                if o and d and o <= 25 and d <= 50:
                    tests["Your rule: dog +300 or shorter, offense top 25, defense top 50"].append(
                        (start, result, won, p))
        for team, pf, pa in ((home, hs, as_), (away, as_, hs)):
            s = totals[season][team]
            s[0] += 1
            s[1] += pf
            s[2] += pa
    return tests, len(games), with_odds


def _summary(bets):
    n = len(bets)
    if not n:
        return None
    res = [r for _, r, _, _ in bets]
    total = sum(res)
    mean = total / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in res) / (n - 1)) if n > 1 else 0
    t = mean / (sd / math.sqrt(n)) if sd > 0 else 0
    cut = int(n * 0.5)
    first, second = res[:cut], res[cut:]
    return {"n": n, "won": sum(1 for b in bets if b[2]), "total": total, "roi": mean / STAKE, "t": t,
            "avg_odds": sum(1 / b[3] - 1 for b in bets) / n,
            "first": sum(first) / max(len(first), 1) / STAKE, "second": sum(second) / max(len(second), 1) / STAKE}


def render_block(con, esc=str):
    if time.time() - _cache["t"] < 1800 and _cache["html"]:
        return _cache["html"]
    try:
        tests, n_games, n_odds = cfb_tests(con)
    except Exception as e:
        return "<h3>🏈 Your hunches</h3><p class='muted'>Couldn't run: %s</p>" % esc(e)
    rows = []
    for name, bets in tests.items():
        s = _summary(bets)
        if not s:
            rows.append("<tr><td>%s</td><td colspan='7' class='muted'>no games matched yet</td></tr>" % esc(name))
            continue
        if s["n"] < 30:
            word, cls = "too few games to tell", "muted"
        elif s["t"] >= 2.5 and s["first"] > 0 and s["second"] > 0:
            word, cls = "looks like a real edge", "pos"
        elif s["t"] >= 1.5 and s["first"] > 0 and s["second"] > 0:
            word, cls = "promising", "pos"
        elif s["t"] <= -2:
            word, cls = "loses money", "neg"
        else:
            word, cls = "could be luck", "muted"
        rows.append("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%.0f%%</td><td class='n'>+%.0f</td>"
                    "<td class='n %s'><b>%+.1f%%</b></td><td class='n %s'>%s$%.0f</td>"
                    "<td class='n'>%+.1f%% / %+.1f%%</td><td class='%s'>%s</td></tr>" % (
                        esc(name), s["n"], 100.0 * s["won"] / s["n"], 100 * s["avg_odds"],
                        "pos" if s["roi"] >= 0 else "neg", 100 * s["roi"],
                        "pos" if s["total"] >= 0 else "neg", "+" if s["total"] >= 0 else "-", abs(s["total"]),
                        100 * s["first"], 100 * s["second"], cls, word))
    html = ("<h3>🏈 Your hunches: college football underdogs</h3>"
            "<p class='muted'>Replays %d saved college football games (%d with sportsbook odds). Offense = points "
            "scored per game, defense = points allowed per game, ranked using only earlier games that season "
            "(teams need 4+ games). $10 per bet at the sportsbook's odds. Compare your rule to the 'no filter' "
            "row: your filters should beat it.</p>"
            "<table><tr><th>Rule</th><th class='n'>Bets</th><th class='n'>Won</th><th class='n'>Avg odds</th>"
            "<th class='n'>Return</th><th class='n'>Profit at $10</th><th class='n'>Older / newer half</th>"
            "<th>Verdict</th></tr>%s</table>" % (n_games, n_odds, "".join(rows)))
    _cache.update(t=time.time(), html=html)
    return html
