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
    ("Esports", "#9B7BEA", r"esports|ebattles|ebasketball|efootball|ehockey|esoccer|nba ?2k|madden|league of legends|counter.strike|valorant|dota|\bfifa\b.*\(|"
                           r"\w+ \(\w{3,}\) vs\.? \w+ \(\w{3,}\)"),
    ("Soccer", "#2EC4B6", r"soccer|\bfc\b|premier league|la liga|serie a|bundesliga|champions league|\bmls\b|"
                          r"brasileir|ligue 1|eredivisie|liga mx|\bcopa\b|\buefa\b|\bfifa\b|world cup|\bcf\b|\bsc\b"),
    ("UFC", "#E15759", r"\bufc\b|\bmma\b|fight night"),
    ("College", "#9B7BEA", r"\bncaa|college|\bcfb\b|\bcbb\b|\(w\)"),
    ("Weather", "#8AB4F8", r"temperature|weather|rain|snow|degrees"),
    ("Crypto", "#F2C14E", r"\bbtc\b|bitcoin|\beth\b|ethereum|solana|\bxrp\b|crypto|doge"),
    ("Politics", "#E58FB8", r"president|\bsenate\b|\belections?\b|trump|congress|governor|\bfed\b|tariff"),
]
LEAGUE_COLORS = {"NFL": "#3FAE6A", "NBA": "#F08A24", "NHL": "#7FC8F8", "MLB": "#E15759"}
SLUG_LEAGUES = {"nfl": "NFL", "nba": "NBA", "nhl": "NHL", "mlb": "MLB", "cfb": "College", "cbb": "College",
                "ncaaf": "College", "ncaab": "College", "epl": "Soccer", "mls": "Soccer", "ufc": "UFC",
                "atp": "Tennis", "wta": "Tennis"}

_cache = {}
_people = {"names": {}, "ts": 0.0}   # "kyrie irving" -> ("NBA", color), learned from other markets


def learn_people(con, now):
    """
    Learn which league a player belongs to from markets that name both, like
    "NBA All-Star Selections - Kyrie Irving". Then a market titled just "Kyrie Irving"
    can be tagged NBA too. Remembered for 10 minutes so pages stay fast.
    """
    if now - _people["ts"] < 600 and _people["names"]:
        return
    names = {}
    try:
        rows = con.execute("SELECT title, slug FROM markets WHERE open=1 AND title LIKE '% - %' AND ("
                           "title LIKE '%NBA%' OR title LIKE '%NFL%' OR title LIKE '%NHL%' OR title LIKE '%MLB%' "
                           "OR title LIKE '%Pro Football%' OR title LIKE '%Pro Basketball%' OR title LIKE '%Pro Hockey%' "
                           "OR title LIKE '%Pro Baseball%' OR title LIKE '%All-Defens%' "
                           "OR slug LIKE '%nba%' OR slug LIKE '%nfl%' OR slug LIKE '%nhl%' OR slug LIKE '%mlb%') "
                           "LIMIT 20000").fetchall()
    except Exception:
        return
    for title, slug in rows:
        t = tag_of(title, slug)
        if not t or t[0] not in LEAGUE_COLORS:
            continue
        who = title.rsplit(" - ", 1)[-1].strip().lower()
        if 3 <= len(who) <= 40 and " " in who and not re.search(r"\d|over|under|yes|no$", who):
            names.setdefault(who, set()).add(t)
    _people["names"] = {k: next(iter(v)) for k, v in names.items() if len(v) == 1}   # skip names used in 2 sports
    _people["ts"] = now
    _cache.clear()


def tag_of(title, slug=""):
    """Returns (label, color) or None."""
    key = (title or "", slug or "")
    if key in _cache:
        return _cache[key]
    if len(_cache) > 20000:      # don't let the label memory grow forever
        _cache.clear()
    low = (title or "").lower()
    found = None
    slug_words = (slug or "").lower().split("-")
    for w in slug_words[:3]:                     # e.g. "nba-...", "aec-nfl-..."
        if w in SLUG_LEAGUES:
            lab = SLUG_LEAGUES[w]
            found = (lab, LEAGUE_COLORS.get(lab) or dict((t[0], t[1]) for t in TOPICS).get(lab, "#8A9BB0"))
            break
    if not found:
        for lab, color, pat in TOPICS[:3]:          # table tennis, tennis, esports before team names
            if re.search(pat, low):
                found = (lab, color)
                break
    if not found:
        for lg in ("NBA", "NFL", "NHL", "MLB"):     # league named outright: "NBA All-Star", "All-NBA Team"
            if re.search(r"\b%s\b" % lg.lower(), low) or (lg == "NBA" and "all-defens" in low):
                found = (lg, LEAGUE_COLORS[lg])
                break
    words = set(re.findall(r"[a-z0-9]+", low))
    if not found and re.search(dict((x[0], x[2]) for x in TOPICS)["College"], low):  # college / women's (W)
        found = ("College", "#9B7BEA")
    if not found:
        m = re.search(r"\bpro (basketball|football|hockey|baseball)\b", low)
        if m:
            lg = {"basketball": "NBA", "football": "NFL", "hockey": "NHL", "baseball": "MLB"}[m.group(1)]
            found = (lg, LEAGUE_COLORS[lg])
    if not found and _people["names"]:
        found = _people["names"].get(low.rsplit(" - ", 1)[-1].strip())   # a known player
    if not found:
        # "basketball / football / hockey event": the pro league only if a pro team is named
        for sport, lg, names in (("basketball", "NBA", NBA), ("football", "NFL", NFL), ("hockey", "NHL", NHL)):
            if sport in low:
                if words & set(names):
                    found = (lg, LEAGUE_COLORS[lg])
                elif sport in ("basketball", "football"):   # no NBA/NFL team named = a college game
                    found = ("College", "#9B7BEA")
                else:
                    found = (sport.title(), "#8A9BB0")
                break
    if not found:
        scores = {lg: len(words & set(names)) for lg, names in (("NFL", NFL), ("NBA", NBA), ("NHL", NHL), ("MLB", MLB))}
        best = max(scores.values())
        leaders = [lg for lg, s in scores.items() if s == best]
        if best and len(leaders) == 1:
            found = (leaders[0], LEAGUE_COLORS[leaders[0]])
    if not found and _people["names"]:
        who = low.rsplit(" - ", 1)[-1].strip()      # "Kyrie Irving" or "... - Kyrie Irving"
        found = _people["names"].get(who)
    if not found:
        for lab, color, pat in TOPICS[3:]:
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
