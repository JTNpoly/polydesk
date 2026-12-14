"""Bet schedule page: every open bet, sorted by when its game / event happens (Central time)."""
import json
import re
import time
from datetime import datetime, timedelta, timezone

import betsum
import paper
import scores
import tags
from pnl import bot_link, esc

CENTRAL = timezone(timedelta(hours=-6))
MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
SCHED_RE = re.compile(r"scheduled for (%s) (\d{1,2}),? (\d{4}) at (\d{1,2}):(\d{2}) ?(am|pm)( utc)?" % MONTHS, re.I)
DAY_RE = re.compile(r"\bon (%s) (\d{1,2})\b" % MONTHS, re.I)


def _ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def when_of(title, game_start, end_date, now):
    """(timestamp, how sure) for when a bet's event happens."""
    t = _ts(game_start)
    if t:
        return t, "game"
    m = SCHED_RE.search(title or "")
    if m:
        mon = MONTHS.split("|").index(m.group(1).lower()) + 1
        h = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "pm" else 0)
        d = datetime(int(m.group(3)), mon, int(m.group(2)), h, int(m.group(5)), tzinfo=timezone.utc)
        return d.timestamp(), "game"   # Polymarket writes these in UTC
    m = DAY_RE.search(title or "")       # "Highest temperature in NYC on December 2?"
    if m:
        mon = MONTHS.split("|").index(m.group(1).lower()) + 1
        year = datetime.fromtimestamp(now, CENTRAL).year
        d = datetime(year, mon, int(m.group(2)), 23, 59, tzinfo=CENTRAL)
        return d.timestamp(), "day"
    t = _ts(end_date)
    if t:
        return t, "ends"
    return None, "?"


def _day_label(t, now):
    d = datetime.fromtimestamp(t, CENTRAL).date()
    today = datetime.fromtimestamp(now, CENTRAL).date()
    nice = datetime.fromtimestamp(t, CENTRAL).strftime("%A, %b ") + str(d.day)
    if d == today:
        return "Today · " + nice
    if d == today + timedelta(days=1):
        return "Tomorrow · " + nice
    return nice


def _clock(t):
    s = datetime.fromtimestamp(t, CENTRAL).strftime("%I:%M %p").lstrip("0")
    return s


def _espn_line(con, now):
    """One line saying whether ESPN scores are flowing, so a missing score is never a mystery."""
    try:
        row = con.execute("SELECT v FROM status WHERE k='revenge'").fetchone()
        rv = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        rv = {}
    if rv.get("error"):
        return ("<p class='neg'><b>Scores paused:</b> ESPN isn't answering right now (%s). "
                "The robot tries again by itself.</p>" % esc(rv["error"][:80]))
    if rv.get("last_ok"):
        mins = (now - rv["last_ok"]) / 60
        return ("<p class='muted'>Scores from ESPN: last checked %.0f min ago, %d game(s) with a live score.</p>"
                % (mins, rv.get("live_scores", 0)))
    return "<p class='muted'>Scores from ESPN: waiting for the robot's first check since its last restart.</p>"


def render_schedule(con, css, live_js=""):
    now = time.time()
    try:
        row = con.execute("SELECT v FROM status WHERE k='game_starts'").fetchone()
        starts = json.loads(row[0]) if row and row[0] else {}
    except Exception:
        starts = {}
    rows = con.execute(
        "SELECT p.bot, p.slug, p.title, p.url, p.side, p.entry_px, p.mark_px, p.qty, p.cost, m.end_date "
        "FROM paper_positions p LEFT JOIN markets m ON m.slug=p.slug WHERE p.status='open'").fetchall()
    items = []
    for bot, slug, title, url, side, px, mark, qty, cost, end in rows:
        gs = starts.get(slug)
        if not gs:
            espn = scores.start_of(con, title, now)      # ESPN knows when the game is
            if espn:
                gs = datetime.fromtimestamp(espn, timezone.utc).isoformat()
        t, sure = when_of(title, gs, end, now)
        if sure == "ends" and paper.one_game(title):
            t, sure = None, "?"     # a game's market "end date" is often weeks after the game: don't show it
        items.append((t if t else 9e12, sure, bot, slug, title, url, side, px, mark, qty, cost))
    items.sort(key=lambda x: (x[0], x[4] or ""))

    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<title>Bet schedule - Poly Desk</title>",
           "<style>%s td.when{white-space:nowrap;font-weight:600} th.n,td.n{text-align:right} "
           "h3.day{margin:22px 0 6px} .soon{color:#7fd88f}</style></head><body>" % css,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a>"
           "<a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a><a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav>"
           "<span class='muted' id='live' style='margin-left:auto'>live</span></header><main>",
           "<h2>Bet schedule</h2>",
           "<p class='muted'>Every open bet (%d), in the order its game happens. Times are Central. "
           "<b>Live now</b> = the game already started.</p>" % len(items), _espn_line(con, now)]
    if not items:
        out.append("<p class='muted'>No open bets right now.</p>")
    groups = []
    for it in items:
        t = it[0]
        if t >= 9e12:
            label = "Game time unknown"
        elif it[1] == "game" and t <= now < t + 4 * 3600:
            label = "Live now (started)"
        elif t < now:
            label = "Finished, waiting for the result"
        else:
            label = _day_label(t, now)
        if not groups or groups[-1][0] != label:
            groups.append((label, []))
        groups[-1][1].append(it)
    for label, group in groups:
        out.append("<h3 class='day'>%s <span class='muted'>(%d)</span></h3>" % (esc(label), len(group)))
        out.append("<table><tr><th>Time</th><th>Bet</th><th>Bot</th><th>Side</th>"
                   "<th class='n'>Paid</th><th class='n'>Worth now</th><th class='n'>If sold now</th></tr>")
        for t, sure, bot, slug, title, url, side, px, mark, qty, cost in group:
            if t >= 9e12:
                when = "?"
            elif sure == "day":
                when = "all day"
            elif sure == "ends":
                when = "ends " + _clock(t)
            else:
                when = _clock(t)
            soon = sure == "game" and 0 < t - now < 3 * 3600
            pnl_now = (qty or 0) * (mark or 0) - (cost or 0) if mark is not None else None
            out.append("<tr><td class='when%s'>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                       "<td class='n'>%.0fc</td><td class='n'>%s</td><td class='n %s'>%s</td></tr>" % (
                           " soon" if soon else "", esc(when),
                           tags.bet_cell(title, url, slug, esc=esc, cut=90) + betsum.summary_html(title, side, esc) + scores.score_html(con, title, t if t < 9e12 else None, esc, winning=(mark is not None and mark > 0.52)), bot_link(bot), esc(side),
                           (px or 0) * 100,
                           "%.0fc" % (mark * 100) if mark is not None else "-",
                           "pos" if (pnl_now or 0) >= 0 else "neg",
                           ("%+.2f" % pnl_now).replace("+", "+$").replace("-", "-$") if pnl_now is not None else "-"))
        out.append("</table>")
    out.append("</main>" + live_js + "</body></html>")
    return "".join(out)
