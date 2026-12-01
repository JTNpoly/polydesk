"""
Sport / topic tags for bet names: a small colored label (NBA, NFL, NHL...) so a long
list of bets is easy to scan. Works from the market title (and slug) alone.
"""

import re

NFL = ("cardinals falcons ravens bills panthers bears bengals browns cowboys broncos lions packers texans colts "
       "jaguars chiefs raiders chargers rams dolphins vikings patriots saints giants jets eagles steelers 49ers "
       "seahawks buccaneers titans commanders").split()
NBA = ("hawks celtics nets hornets bulls cavaliers mavericks nuggets pistons warriors rockets pacers clippers lakers "
       "grizzlies heat bucks timberwolves pelicans knicks thunder magic 76ers suns blazers kings spurs raptors jazz "
       "wizards").split()
NHL = ("ducks bruins sabres flames hurricanes blackhawks avalanche jackets stars wings oilers panthers kings wild "
       "canadiens predators devils islanders rangers senators flyers penguins sharks kraken blues lightning leafs "
       "mammoth canucks knights capitals jets").split()
MLB = ("diamondbacks braves orioles sox cubs reds guardians rockies tigers astros royals angels dodgers marlins "
       "brewers twins mets yankees athletics phillies pirates padres giants mariners cardinals rays rangers "
       "nationals").split()

# label -> (dot color, words/phrases that mean it)
TOPICS = [
    ("Table tennis", "#C6E05A", r"table.tennis|setka"),
    ("Tennis", "#C6E05A", r"\btennis\b|\batp\b|\bwta\b|\bsets?\b"),
    ("Soccer", "#2EC4B6", r"soccer|\bfc\b|premier league|la liga|serie a|bundesliga|champions league|\bmls\b"),
    ("UFC", "#E15759", r"\bufc\b|\bmma\b|fight night"),
    ("College", "#9B7BEA", r"\bncaa|college|\bcfb\b|\bcbb\b"),
    ("Esports", "#9B7BEA", r"esports|league of legends|counter.strike|valorant|dota"),
    ("Weather", "#8AB4F8", r"temperature|weather|rain|snow|degrees"),
    ("Crypto", "#F2C14E", r"\bbtc\b|bitcoin|\beth\b|ethereum|solana|\bxrp\b|crypto|doge"),
    ("Politics", "#E58FB8", r"president|senate|election|trump|congress|governor|\bfed\b|tariff"),
]
LEAGUE_COLORS = {"NFL": "#3FAE6A", "NBA": "#F08A24", "NHL": "#7FC8F8", "MLB": "#E15759"}
SLUG_LEAGUES = {"nfl": "NFL", "nba": "NBA", "nhl": "NHL", "mlb": "MLB", "cfb": "College", "cbb": "College",
                "ncaaf": "College", "ncaab": "College", "epl": "Soccer", "mls": "Soccer", "ufc": "UFC",
                "atp": "Tennis", "wta": "Tennis"}

_cache = {}


def tag_of(title, slug=""):
    """Returns (label, color) or None."""
    key = (title or "", slug or "")
    if key in _cache:
        return _cache[key]
    low = (title or "").lower()
    found = None
    first = (slug or "").lower().split("-", 1)[0]
    if first in SLUG_LEAGUES:
        lab = SLUG_LEAGUES[first]
        found = (lab, LEAGUE_COLORS.get(lab) or dict((t[0], t[1]) for t in TOPICS).get(lab, "#8A9BB0"))
    if not found:
        for lab, color, pat in TOPICS[:2]:          # table tennis before team names (player names only)
            if re.search(pat, low):
                found = (lab, color)
                break
    if not found:
        if "football" in low:
            found = ("NFL", LEAGUE_COLORS["NFL"]) if not re.search(TOPICS[4][2], low) else ("College", "#9B7BEA")
        elif "hockey" in low:
            found = ("NHL", LEAGUE_COLORS["NHL"])
        elif "basketball" in low:
            found = ("NBA", LEAGUE_COLORS["NBA"]) if not re.search(TOPICS[4][2], low) else ("College", "#9B7BEA")
    if not found:
        words = set(re.findall(r"[a-z0-9]+", low))
        scores = {lg: len(words & set(names)) for lg, names in (("NFL", NFL), ("NBA", NBA), ("NHL", NHL), ("MLB", MLB))}
        best = max(scores.values())
        leaders = [lg for lg, s in scores.items() if s == best]
        if best and len(leaders) == 1:
            found = (leaders[0], LEAGUE_COLORS[leaders[0]])
    if not found:
        for lab, color, pat in TOPICS[2:]:
            if re.search(pat, low):
                found = (lab, color)
                break
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = found
    return found


def tag_html(title, slug=""):
    t = tag_of(title, slug)
    if not t:
        return ""
    return "<span class='stag' style='--c:%s'>%s</span>" % (t[1], t[0])


def bet_cell(title, url="", slug="", esc=None, cut=110):
    esc = esc or (lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "&#39;"))
    name = esc((title or "")[:cut])
    if url:
        name = "<a href='%s' target='_blank' rel='noopener'>%s</a>" % (esc(url), name)
    return tag_html(title, slug) + name
