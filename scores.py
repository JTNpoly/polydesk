"""Find the ESPN game (and its score) behind a bet's title."""
import re
import time

_cache = {"t": 0, "games": []}


def _games(con):
    if time.time() - _cache["t"] > 30:
        try:
            _cache["games"] = con.execute(
                "SELECT league, start, home, away, home_loc, away_loc, live_home, live_away, status_text, done, "
                "home_score, away_score FROM espn_games WHERE start > ?", (time.time() - 3 * 86400,)).fetchall()
        except Exception:
            _cache["games"] = []
        _cache["t"] = time.time()
    return _cache["games"]


def _names(full, loc):
    """Ways a title may write a team: 'Grizzlies', 'Memphis', 'Wake Forest'."""
    out = set()
    full = (full or "").strip()
    loc = (loc or "").strip()
    if loc:
        out.add(loc.lower())
        nick = full[len(loc):].strip() if full.lower().startswith(loc.lower()) else ""
        if nick:
            out.add(nick.lower())
    elif full:
        out.add(full.split()[-1].lower())
    return {n for n in out if len(n) >= 3}


def _has(low, names):
    return any(re.search(r"(?<![a-z])%s(?![a-z])" % re.escape(n), low) for n in names)


def find(con, title, when=None):
    """(away, away score, home, home score, clock text, finished) or None."""
    low = (title or "").lower()
    if " vs" not in low and " at " not in low and "@" not in low:
        return None
    best = None
    for league, start, home, away, hloc, aloc, lh, la, txt, done, hs, as_ in _games(con):
        if when and abs((start or 0) - when) > 14 * 3600:
            continue
        if _has(low, _names(home, hloc)) and _has(low, _names(away, aloc)):
            gap = abs((start or 0) - (when or time.time()))
            if best is None or gap < best[0]:
                h = hs if done and hs is not None else lh
                a = as_ if done and as_ is not None else la
                nick = lambda full, loc: (full[len(loc):].strip() if loc and full.startswith(loc) else "") or full.split()[-1]
                best = (gap, (nick(away, aloc), a, nick(home, hloc), h, txt or "", bool(done)))
    return best[1] if best else None


def score_html(con, title, when=None, esc=str, winning=None):
    """winning: True = our side is ahead (green), False = behind or tied (grey), None = unknown."""
    g = find(con, title, when)
    if not g:
        return ""
    away, a, home, h, txt, done = g
    if a is None or h is None:
        return ""
    short = lambda n: n
    color = "#9aa7b8"   # always grey
    return ("<div style='margin-top:4px;font-family:-apple-system,BlinkMacSystemFont,\"Segoe UI\",Arial,sans-serif;"
            "font-size:14px;font-weight:700;color:%s'>%s %d &ndash; %d %s"
            "<span style='font-weight:500;opacity:.8'> &middot; %s</span></div>" % (
                color, esc(short(away)), a, h, esc(short(home)), esc(txt or ("Final" if done else "live"))))


def start_of(con, title, now=None):
    """When the game in this title starts, from ESPN's schedule (nearest match to now), or None."""
    now = now or time.time()
    low = (title or "").lower()
    if " vs" not in low and " at " not in low and "@" not in low:
        return None
    best = None
    for league, start, home, away, hloc, aloc, *_ in _games(con):
        if not start or abs(start - now) > 7 * 86400:
            continue
        if _has(low, _names(home, hloc)) and _has(low, _names(away, aloc)):
            gap = abs(start - now)
            if best is None or gap < best[0]:
                best = (gap, start)
    return best[1] if best else None
