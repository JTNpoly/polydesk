"""Turn a Polymarket title + side into a short plain sentence: 'Knicks win by 3+'."""
import math
import re

ABBR = re.compile(r"^(?:[A-Z]{2,4}\s+)")   # "NY Knicks" -> "Knicks"


def _team(s):
    s = (s or "").strip(" ?.-")
    s = re.sub(r"\s*\(.*?\)\s*$", "", s)
    s = ABBR.sub("", s) if len(s.split()) > 1 else s
    return s.strip()


def _num(x):
    x = float(x)
    return int(x) if x == int(x) else x


def _stat(word):
    word = word.lower().strip()
    return {"points": "points", "total rebounds": "rebounds", "rebounds": "rebounds", "assists": "assists",
            "combined points, rebounds and assists": "pts+reb+ast"}.get(word, word)


PERIOD = re.compile(r"\((1st|2nd|3rd|4th) (quarter|half|period)\)", re.I)


def summary(title, side):
    s = _summary(title, side)
    m = PERIOD.search(title or "")
    if s and m and m.group(0).lower() not in s.lower():
        s += " " + m.group(0).lower()
    return s


def _summary(title, side):
    t = PERIOD.sub("", title or "").strip()
    yes = (side or "").upper() == "YES"
    # Spreads: "Will the NY Knicks cover -2.5 vs the MIL Bucks in ..."
    m = re.search(r"will the (.+?) cover ([+-]?\d+(?:\.\d+)?) vs the (.+?) in ", t, re.I)
    if m:
        a, line, b = _team(m.group(1)), float(m.group(2)), _team(m.group(3))
        if line < 0:   # a must win by more than |line|
            need = math.floor(abs(line)) + 1
            return ("%s win by %d+" % (a, need)) if yes else ("%s win, or lose by %d or less" % (b, need - 1))
        keep = math.floor(line)   # a +2.5: a can lose by up to 2
        return ("%s win, or lose by %d or less" % (a, keep)) if yes else ("%s win by %d+" % (b, keep + 1))
    # Totals: "Will the total in A vs. B be more than 10.5? - Over"
    m = re.search(r"total in (.+?) be more than (\d+(?:\.\d+)?)", t, re.I)
    if m:
        x = float(m.group(2))
        return ("Over %s total points" % _num(x)) if yes else ("Under %s total points" % _num(x))
    # Player props: "Will Zion Williamson record at least 20 points in ..."
    m = re.search(r"will (.+?) record at least (\d+(?:\.\d+)?) (.+?) in ", t, re.I)
    if m:
        who, n, stat = m.group(1).strip(), _num(m.group(2)), _stat(m.group(3))
        return ("%s gets %s+ %s" % (who, n, stat)) if yes else ("%s gets under %s %s" % (who, n, stat))
    # Head to head: "A vs. B - Who will win ... - Team" or "Who will win ... event A vs B ..."
    m = re.search(r"^(.+?) vs\.? (.+?) - who will win", t, re.I) or \
        re.search(r"who will win in the upcoming \w+(?: \w+)? event (.+?) vs\.? (.+?)(?: scheduled| -|\?|$)", t, re.I)
    if m:
        a, b = _team(m.group(1)), _team(m.group(2))
        tail = t.rsplit(" - ", 1)[-1].lower() if " - " in t else ""
        def named(team):   # does the title's last part name this team? ("... - Memphis Grizzlies")
            return any(w in tail for w in team.lower().split() if len(w) > 3)
        if tail and named(b) and not named(a):
            a, b = b, a           # YES is the second team
        return "%s to win" % (a if yes else b)
    # "Will A beat B"
    m = re.search(r"will (?:the )?(.+?) (?:beat|defeat) (?:the )?(.+?)[?(]", t, re.I)
    if m:
        a, b = _team(m.group(1)), _team(m.group(2))
        return ("%s to win" % a) if yes else ("%s to win" % b)
    # Ranges like "Highest temperature in NYC on December 2? - 48 to 49"
    m = re.search(r"^(.+?)\? - (.+)$", t)
    if m and len(m.group(2)) < 30:
        return ("%s: %s" % (m.group(1), m.group(2))) if yes else ("%s: not %s" % (m.group(1), m.group(2)))
    # Anything else: plain yes / no on the question
    q = re.sub(r"\s+", " ", t).rstrip("?")
    return ("YES: " if yes else "NO: ") + q[:80]


def summary_html(title, side, esc=str):
    s = summary(title, side)
    return ("<div style='font-family:-apple-system,BlinkMacSystemFont,\"Segoe UI\",Arial,sans-serif;"
            "font-size:14px;font-weight:700;margin-top:3px;color:#e8edf5'>📣 Cheer for: %s</div>" % esc(s)) if s else ""
