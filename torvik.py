"""
Free add-on: Bart Torvik's T-Rank (a free, KenPom-style college basketball rating; the site offers its
season files for download). Read once every 6 hours from barttorvik.com/<year>_team_results.csv.
Gives each team an adjusted efficiency margin (points per 100 possessions better than average).
If the site can't be reached, the CBB bot keeps using the homemade rating.
"""
import csv
import io
import logging
import time
import urllib.request
from datetime import datetime, timezone

log = logging.getLogger("polydesk")
_state = {"t": 0, "teams": {}, "error": "", "season": None}


def _season_year(ts):
    d = datetime.fromtimestamp(ts, timezone.utc)
    return d.year + 1 if d.month >= 8 else d.year      # 2026-27 season = "2027"


def _norm(name):
    n = (name or "").lower().replace("st.", "state").replace("&", "and")
    for w in (" university", " univ", "'", ".", "(", ")"):
        n = n.replace(w, "")
    return " ".join(n.split())


def refresh(force=False):
    t = time.time()
    if not force and t - _state["t"] < 6 * 3600:
        return _state
    _state["t"] = t
    year = _season_year(t)
    url = "https://barttorvik.com/%d_team_results.csv" % year
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 PolyDesk (personal research)"})
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode("utf-8", "replace")
        rows = list(csv.reader(io.StringIO(text)))
        head = [h.strip().lower() for h in rows[0]]
        i_team = head.index("team")
        i_o = head.index("adjoe")
        i_d = head.index("adjde")
        i_rank = head.index("rank") if "rank" in head else None
        teams = {}
        for r in rows[1:]:
            try:
                teams[_norm(r[i_team])] = {"name": r[i_team], "margin": float(r[i_o]) - float(r[i_d]),
                                           "rank": int(float(r[i_rank])) if i_rank is not None else None}
            except (ValueError, IndexError):
                continue
        if len(teams) > 100:
            _state.update(teams=teams, error="", season=year)
        else:
            _state["error"] = "file looked empty (%d teams)" % len(teams)
    except Exception as e:
        _state["error"] = "couldn't read T-Rank: %s" % str(e)[:120]
        log.info("T-Rank: %s", _state["error"])
    return _state


def margin(espn_name, espn_location=None):
    """T-Rank margin for an ESPN team ('Kansas Jayhawks', location 'Kansas'), or None."""
    teams = _state["teams"]
    if not teams:
        return None
    for key in (_norm(espn_location), _norm(espn_name)):
        if key and key in teams:
            return teams[key]["margin"]
    full = _norm(espn_name)
    for k, v in teams.items():         # 'kansas state wildcats' -> 'kansas state'
        if full.startswith(k + " ") and len(k) > 3:
            return v["margin"]
    return None


def status():
    return {"teams": len(_state["teams"]), "season": _state["season"], "error": _state["error"],
            "age_h": (time.time() - _state["t"]) / 3600 if _state["t"] else None}
