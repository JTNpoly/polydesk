"""
Poly Desk - P&L page (/pnl): a deeper look at where the pretend money went.

Everything here is computed from the paper_positions table:
  realized   = profit/loss of finished bets (after all fees)
  open P&L   = what open bets are worth now minus what they cost
  fees       = entry + exit fees paid
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone

import paper
import betsum
import scores
import tags

CHI = timezone(timedelta(hours=-6))   # Jack's time (CST)

SERIES = "#FFB547"   # scoreboard amber: the one line that matters     # categorical slot 1, dark mode
POS, NEG = "#3DDC84", "#FF6B6B"


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace("'", "&#39;").replace('"', "&quot;"))


def money(x):
    return ("+" if x >= 0 else "-") + "$" + "{:,.2f}".format(abs(x))


def cls(x):
    return "pos" if x > 0.005 else ("neg" if x < -0.005 else "")


def running_bots(con):
    row = con.execute("SELECT v FROM status WHERE k='paper_enabled'").fetchone()
    return json.loads(row[0]) if row and row[0] else list(paper.BOTS)


def start_of(con, bot):
    r = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("start:" + bot,)).fetchone()
    return float(r[0]) if r else 0.0


def history_points(con, bots, start_total):
    """
    P&L % over time for these bots.
    Before per-bot snapshots existed: finished bets only (open bets not counted).
    After: true value from 5-minute snapshots (cash + open bets).
    """
    ph = ",".join("?" * len(bots))
    snaps = con.execute(
        "SELECT ts, SUM(equity - start) FROM paper_bot_equity WHERE bot IN (%s) GROUP BY ts ORDER BY ts" % ph,
        bots).fetchall()
    first_snap = snaps[0][0] if snaps else None
    pts, run = [], 0.0
    q = "SELECT closed_ts, pnl FROM paper_positions WHERE status='closed' AND pnl IS NOT NULL AND bot IN (%s)" % ph
    rows = con.execute(q + " ORDER BY closed_ts", bots).fetchall()
    for ts, pnl in rows:
        if first_snap and ts >= first_snap:
            break
        run += pnl
        pts.append((ts, run, "finished bets only"))
    for ts, v in snaps:
        # only use a snapshot if every bot was in it (bots added later would make a fake jump)
        pts.append((ts, v, "cash + open bets"))
    if not start_total:
        return []
    return [(ts, 100.0 * v / start_total, how) for ts, v, how in pts]


def line_chart(points, now_pct, start_money=0.0):
    """One series: P&L % over time, zero line, crosshair tooltip."""
    if points:
        points = list(points) + [(time.time(), now_pct, "now (cash + open bets)")]
    if len(points) < 2:
        return "<p class='muted'>Not enough history yet: the chart fills in as bets finish.</p>"
    W, H, L, R, T, B = 1100, 230, 52, 16, 14, 30
    xs = [p[0] for p in points]
    ys = [p[1] for p in points] + [0.0, now_pct]
    x0, x1 = min(xs), max(xs) if max(xs) > min(xs) else min(xs) + 1
    lo, hi = min(ys), max(ys)
    pad = max(1.0, (hi - lo) * 0.1)
    lo, hi = lo - pad, hi + pad

    def X(ts):
        return L + (ts - x0) / (x1 - x0) * (W - L - R)

    def Y(v):
        return T + (hi - v) / (hi - lo) * (H - T - B)

    path = "M" + " L".join("%.1f,%.1f" % (X(ts), Y(v)) for ts, v, _ in points)
    ticks = []
    step = max(1, round((hi - lo) / 4))
    v = int(lo // step) * step
    while v <= hi:
        if v >= lo:
            ticks.append(v)
        v += step
    grid = "".join(
        "<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' stroke='%s' stroke-width='1'/>"
        "<text x='%d' y='%.1f' fill='#8A9BB0' font-size='12' text-anchor='end'>%+d%%</text>" % (
            L, W - R, Y(t), Y(t), "#5a7190" if t == 0 else "#223853", L - 6, Y(t) + 4, t) for t in ticks)
    days = []
    d = datetime.fromtimestamp(x0, CHI).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    while d.timestamp() < x1:
        days.append(d)
        d += timedelta(days=1)
    xlab = "".join("<line x1='%.1f' x2='%.1f' y1='%d' y2='%d' stroke='#223853'/>"
                   "<text x='%.1f' y='%d' fill='#8A9BB0' font-size='12' text-anchor='middle'>%s</text>" % (
                       X(d.timestamp()), X(d.timestamp()), T, H - B, X(d.timestamp()), H - 10,
                       d.strftime("%a %b %-d")) for d in days)
    data = json.dumps([[round(X(ts), 1), round(Y(v), 1), round(v, 2),
                        datetime.fromtimestamp(ts, CHI).strftime("%a %b %-d, %-I:%M %p"), how,
                        round(v * start_money / 100.0, 2)] for ts, v, how in points])
    end = points[-1]
    return """
<div class='chartbox' style='position:relative'>
<svg id='pnlchart' viewBox='0 0 %d %d' width='100%%' role='img' aria-label='P&amp;L percent over time'>
%s%s
<path d='%s' fill='none' stroke='%s' stroke-width='2' stroke-linejoin='round' stroke-linecap='round'/>
<circle cx='%.1f' cy='%.1f' r='4' fill='%s' stroke='#161E27' stroke-width='2'/>
<text x='%.1f' y='%.1f' fill='#E9EEF3' font-size='13' font-weight='600' text-anchor='end' stroke='#161E27' stroke-width='5' paint-order='stroke'>now %+.1f%%</text>
<line id='xh' y1='%d' y2='%d' stroke='#9c9c9c' stroke-width='1' visibility='hidden'/>
<circle id='xd' r='5' fill='%s' stroke='#161E27' stroke-width='2' visibility='hidden'/>
<rect x='%d' y='%d' width='%d' height='%d' fill='transparent' id='hit'/>
</svg>
<div id='tip' style='position:absolute;display:none;background:#1B3049;border:1px solid #2c4666;border-radius:6px;
padding:6px 9px;font-size:12px;pointer-events:none;white-space:nowrap'></div>
</div>
<script>
(function(){
 var pts=%s, svg=document.getElementById('pnlchart'), tip=document.getElementById('tip'),
     xh=document.getElementById('xh'), xd=document.getElementById('xd');
 svg.addEventListener('mousemove', function(e){
   var r=svg.getBoundingClientRect(), sx=(e.clientX-r.left)*%d/r.width, best=pts[0];
   for (var i=0;i<pts.length;i++){ if (Math.abs(pts[i][0]-sx)<Math.abs(best[0]-sx)) best=pts[i]; }
   xh.setAttribute('x1',best[0]); xh.setAttribute('x2',best[0]); xh.setAttribute('visibility','visible');
   xd.setAttribute('cx',best[0]); xd.setAttribute('cy',best[1]); xd.setAttribute('visibility','visible');
   tip.style.display='block';
   var usd = best[5]; var money = (usd>=0?'+$':'-$') + Math.abs(usd).toFixed(2);
   tip.innerHTML='<b>'+money+'</b> ('+(best[2]>=0?'+':'')+best[2].toFixed(1)+'%%) &middot; '+best[3]+
                 '<br><span style="color:#8A9BB0">'+best[4]+'</span>';
   var left=best[0]*r.width/%d+12; if (left>r.width-170) left-=190;
   tip.style.left=left+'px'; tip.style.top=(best[1]*r.height/%d-10)+'px';
 });
 svg.addEventListener('mouseleave', function(){ tip.style.display='none';
   xh.setAttribute('visibility','hidden'); xd.setAttribute('visibility','hidden'); });
})();
</script>""" % (W, H, grid, xlab, path, SERIES, X(end[0]), Y(end[1]), SERIES, X(end[0]) - 10, Y(end[1]) - 14,
                 now_pct, T, H - B, SERIES, L, T, W - L - R, H - T - B, data, W, W, H)


def spark(vals):
    """Tiny cumulative line for one bot (neutral, no axes)."""
    if len(vals) < 2:
        return ""
    w, h = 90, 22
    lo, hi = min(vals + [0]), max(vals + [0])
    rng = (hi - lo) or 1
    pts = " ".join("%.1f,%.1f" % (i * w / (len(vals) - 1), h - 2 - (v - lo) / rng * (h - 4))
                   for i, v in enumerate(vals))
    zero = h - 2 - (0 - lo) / rng * (h - 4)
    return ("<svg width='%d' height='%d'><line x1='0' x2='%d' y1='%.1f' y2='%.1f' stroke='#2c4666'/>"
            "<polyline points='%s' fill='none' stroke='%s' stroke-width='1.5'/></svg>" % (
                w, h, w, zero, zero, pts, POS if vals[-1] >= 0 else NEG))


def bucket_table(title, note, rows):
    """rows: [(label, bets, wins, pnl, cost)]"""
    out = ["<h2>%s</h2><p class='muted'>%s</p><table><tr><th>Group</th><th class='n'>Finished bets</th>"
           "<th class='n'>Win %%</th><th class='n'>Profit</th><th class='n'>Return on money bet</th></tr>" % (
               title, note)]
    for label, n, w, pnl, cost in rows:
        if not n:
            continue
        out.append("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%.0f%%</td><td class='n %s'>%s</td>"
                   "<td class='n %s'>%+.1f%%</td></tr>" % (esc(label), n, 100.0 * w / n, cls(pnl), money(pnl),
                                                          cls(pnl), 100.0 * pnl / cost if cost else 0))
    out.append("</table>")
    return "".join(out)


def running_chart(con):
    """The dashboard's chart: running bots' P&L % over time."""
    bots = [b for b in running_bots(con) if start_of(con, b)]
    if not bots:
        return ""
    start = sum(start_of(con, b) for b in bots)
    now = 0.0
    for b in bots:
        r = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + b,)).fetchone()
        held = con.execute("SELECT COALESCE(SUM(qty*mark_px),0) FROM paper_positions WHERE bot=? AND status='open'",
                           (b,)).fetchone()[0]
        now += (float(r[0]) if r else 0.0) + held - start_of(con, b)
    return line_chart(history_points(con, bots, start), 100.0 * now / start, start)


def bot_link(b):
    import urllib.parse
    return "<a href='/bot?name=%s'>%s</a>" % (urllib.parse.quote(b), esc(b))


def render_pnl(con, css, show_all=False, live_js=""):
    t = time.time()
    running = running_bots(con)
    all_bots = [r[0] for r in con.execute("SELECT DISTINCT bot FROM paper_positions")] + list(running)
    bots = sorted(set(all_bots)) if show_all else [b for b in running]
    bots = [b for b in bots if start_of(con, b)] or bots
    ph = ",".join("?" * len(bots)) if bots else "''"
    start_total = sum(start_of(con, b) for b in bots)

    def cash(b):
        r = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + b,)).fetchone()
        return float(r[0]) if r else 0.0

    open_val = {b: con.execute("SELECT COALESCE(SUM(qty*mark_px),0), COALESCE(SUM(qty*mark_px - cost),0) "
                               "FROM paper_positions WHERE bot=? AND status='open'", (b,)).fetchone()
                for b in bots}
    now_total = sum(cash(b) + open_val[b][0] for b in bots) - start_total
    now_pct = 100.0 * now_total / start_total if start_total else 0.0
    realized = con.execute("SELECT COALESCE(SUM(pnl),0) FROM paper_positions WHERE status='closed' AND bot IN (%s)"
                           % ph, bots).fetchone()[0] if bots else 0
    unreal = sum(open_val[b][1] for b in bots)
    fees = con.execute("SELECT COALESCE(SUM(COALESCE(entry_fee,0)+COALESCE(exit_fee,0)),0) FROM paper_positions "
                       "WHERE bot IN (%s)" % ph, bots).fetchone()[0] if bots else 0
    bet = con.execute("SELECT COALESCE(SUM(cost),0) FROM paper_positions WHERE bot IN (%s)" % ph,
                      bots).fetchone()[0] if bots else 0

    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<title>Poly Desk - P&amp;L</title>",
           "<style>%s .chartbox{padding:14px;margin:8px 0 18px} th.n{text-align:right}</style>"
           "</head><body>" % css,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a><a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
           "<a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav>"
           "<span class='muted' id='live' style='margin-left:auto'>live</span></header><main>"]
    out.append("<div class='chips' style='margin-top:12px'><a class='chip%s' href='/pnl'>Running bots</a>"
               "<a class='chip%s' href='/pnl?all=1'>All time, every bot</a></div>" % (
                   "" if show_all else " here", " here" if show_all else ""))

    # ---- headline cards
    out.append("<div class='cards'>")
    for k, v, c in (("P&amp;L now (%d bots)" % len(bots), "%s (%+.1f%%)" % (money(now_total), now_pct), cls(now_total)),
                    ("Finished bets", money(realized), cls(realized)),
                    ("Open bets (if sold now)", money(unreal), cls(unreal)),
                    ("Fees paid", "-$%s" % "{:,.2f}".format(fees), "neg" if fees > 0.005 else ""),
                    ("P&amp;L before fees", money(now_total + fees), cls(now_total + fees)),
                    ("Money bet in total", "$%s" % "{:,.0f}".format(bet), "")):
        out.append("<div class='card'><div class='k'>%s</div><div class='v %s'>%s</div></div>" % (k, c, v))
    out.append("</div>")

    # ---- history chart
    out.append("<h2>P&amp;L %% over time</h2><p class='muted'>Hover to see the value at any time. Earlier part counts "
               "finished bets only; from %s on it also counts open bets (5-minute snapshots).</p>" % (
                   "the first snapshot"))
    out.append(line_chart(history_points(con, bots, start_total), now_pct, start_total) if bots else "")

    # ---- per-bot deep dive
    try:
        out.append(games_block(con))
    except Exception as e:
        out.append("<p class='muted'>Best/worst games: error (%s)</p>" % esc(e))
    out.append("<h2>Each bot, in depth</h2><p class='muted'><b>Needs to win</b> = the win % a bot needs just to "
               "break even, given how big its wins and losses are. If <b>Win %</b> is below it, the bot loses money. "
               "<b>Before fees</b> shows whether the idea works and fees are what's sinking it.</p>")
    out.append("<table><tr><th>Bot</th><th class='n'>Finished</th><th class='n'>Win %</th><th class='n'>Needs to win</th>"
               "<th class='n'>Avg win</th><th class='n'>Avg loss</th><th class='n'>Finished P&amp;L</th>"
               "<th class='n'>Open P&amp;L</th><th class='n'>Fees</th><th class='n'>Before fees</th>"
               "<th class='n'>Return on money bet</th><th class='n'>Avg hold</th><th class='n'>Best</th>"
               "<th class='n'>Worst</th><th>Trend</th></tr>")
    rows = []
    for b in bots:
        pn = [r[0] for r in con.execute("SELECT pnl FROM paper_positions WHERE bot=? AND status='closed' AND pnl IS NOT "
                                        "NULL ORDER BY closed_ts", (b,))]
        wins = [x for x in pn if x > 0]
        losses = [x for x in pn if x <= 0]
        r = con.execute("SELECT COALESCE(SUM(COALESCE(entry_fee,0)+COALESCE(exit_fee,0)),0), COALESCE(SUM(cost),0), "
                        "AVG(CASE WHEN status='closed' THEN closed_ts - opened_ts END) FROM paper_positions WHERE bot=?",
                        (b,)).fetchone()
        b_fees, b_cost, hold = r
        fin = sum(pn)
        op = open_val[b][1]
        avg_w = sum(wins) / len(wins) if wins else 0
        avg_l = -sum(losses) / len(losses) if losses else 0
        need = 100.0 * avg_l / (avg_w + avg_l) if (avg_w + avg_l) > 0 and wins and losses else None
        cum, run = [], 0.0
        for x in pn:
            run += x
            cum.append(run)
        rows.append((fin + op, b, len(pn), wins, need, avg_w, avg_l, fin, op, b_fees, b_cost, hold, pn, cum))
    for tot, b, n, wins, need, avg_w, avg_l, fin, op, b_fees, b_cost, hold, pn, cum in sorted(rows, reverse=True):
        winp = 100.0 * len(wins) / n if n else None
        hold_s = "-" if not hold else ("%.0f min" % (hold / 60) if hold < 5400 else "%.1f h" % (hold / 3600)
                                       if hold < 172800 else "%.1f days" % (hold / 86400))
        out.append(
            "<tr><td><b>%s</b>%s</td><td class='n'>%d</td><td class='n'>%s</td><td class='n'>%s</td>"
            "<td class='n'>%s</td><td class='n'>%s</td><td class='n %s'>%s</td><td class='n %s'>%s</td>"
            "<td class='n'>%s</td><td class='n %s'>%s</td><td class='n %s'>%s</td><td class='n'>%s</td>"
            "<td class='n'>%s</td><td class='n'>%s</td><td>%s</td></tr>" % (
                bot_link(b), "" if b in running else " <span class='pill'>paused</span>", n,
                "-" if winp is None else "%.0f%%" % winp,
                "-" if need is None else "%.0f%%" % need,
                "-" if not wins else "+$%.2f" % avg_w, "-" if n == len(wins) else "-$%.2f" % avg_l,
                cls(fin), money(fin), cls(op), money(op), ("-$%.2f" % b_fees) if b_fees >= 0.005 else "$0.00",
                cls(fin + op + b_fees), money(fin + op + b_fees),
                cls(fin + op), ("%+.1f%%" % (100.0 * (fin + op) / b_cost)) if b_cost else "-",
                hold_s, ("+$%.2f" % max(pn)) if pn and max(pn) > 0 else "-",
                ("-$%.2f" % -min(pn)) if pn and min(pn) < 0 else "-", spark(cum)))
    out.append("</table>")

    # ---- daily P&L by bot (Chicago days)
    days = [(datetime.now(CHI).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=i)) for i in range(6, -1, -1)]
    out.append("<h2>Day by day (finished bets)</h2><p class='muted'>Profit from bets that finished each day, "
               "Central time. Blank = no finished bets that day.</p><table><tr><th>Bot</th>%s<th class='n'>7 days</th>"
               "</tr>" % "".join("<th class='n'>%s</th>" % d.strftime("%a %-m/%-d") for d in days))
    totals = [0.0] * 7
    for b in bots:
        cells, week = [], 0.0
        for i, d in enumerate(days):
            s, e = d.timestamp(), (d + timedelta(days=1)).timestamp()
            r = con.execute("SELECT COUNT(*), COALESCE(SUM(pnl),0) FROM paper_positions WHERE bot=? AND "
                            "status='closed' AND closed_ts>=? AND closed_ts<?", (b, s, e)).fetchone()
            if r[0]:
                cells.append("<td class='n %s' title='%d bets'>%s</td>" % (cls(r[1]), r[0], money(r[1])))
                totals[i] += r[1]
                week += r[1]
            else:
                cells.append("<td class='n muted'></td>")
        if any("title=" in c for c in cells):
            out.append("<tr><td>%s</td>%s<td class='n %s'><b>%s</b></td></tr>" % (
                bot_link(b), "".join(cells), cls(week), money(week)))
    out.append("<tr><td><b>All</b></td>%s<td class='n %s'><b>%s</b></td></tr></table>" % (
        "".join("<td class='n %s'><b>%s</b></td>" % (cls(x), money(x) if x else "") for x in totals),
        cls(sum(totals)), money(sum(totals))))

    # ---- breakdowns
    def grouped(expr):
        return con.execute(
            "SELECT %s AS g, COUNT(*), SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END), COALESCE(SUM(pnl),0), "
            "COALESCE(SUM(cost),0) FROM paper_positions p LEFT JOIN markets m ON m.slug=p.slug "
            "WHERE p.status='closed' AND p.bot IN (%s) GROUP BY g ORDER BY SUM(pnl)" % (expr, ph), bots).fetchall()

    out.append(bucket_table("By category", "Which kinds of markets make or lose money.",
                            [(r[0] or "unknown", r[1], r[2], r[3], r[4]) for r in grouped("COALESCE(m.category,'?')")]))
    price = ("CASE WHEN p.entry_px < 0.10 THEN '1) under 10c' WHEN p.entry_px < 0.25 THEN '2) 10-25c' "
             "WHEN p.entry_px < 0.50 THEN '3) 25-50c' WHEN p.entry_px < 0.75 THEN '4) 50-75c' "
             "WHEN p.entry_px < 0.90 THEN '5) 75-90c' ELSE '6) 90c and up' END")
    out.append(bucket_table("By price paid", "Cheap long shots vs expensive favorites: where is the money lost?",
                            sorted([(r[0][3:], r[1], r[2], r[3], r[4]) for r in grouped(price)],
                                   key=lambda x: ["under", "10-", "25-", "50-", "75-", "90c"].index(
                                       next(k for k in ["under", "10-", "25-", "50-", "75-", "90c"] if x[0].startswith(k))))))
    out.append(bucket_table("By side", "Betting that something happens (YES) vs doesn't (NO).",
                            [(r[0], r[1], r[2], r[3], r[4]) for r in grouped("p.side")]))
    hold = ("CASE WHEN p.closed_ts - p.opened_ts < 900 THEN '1) under 15 min' WHEN p.closed_ts - p.opened_ts < 7200 "
            "THEN '2) 15 min - 2 h' WHEN p.closed_ts - p.opened_ts < 86400 THEN '3) 2 h - 1 day' ELSE '4) over 1 day' END")
    out.append(bucket_table("By how long the bet was held", "Quick flips vs bets held to the result.",
                            sorted([(r[0][3:], r[1], r[2], r[3], r[4]) for r in grouped(hold)],
                                   key=lambda x: ["under", "15 m", "2 h", "over"].index(
                                       next(k for k in ["under", "15 m", "2 h", "over"] if x[0].startswith(k))))))
    out.append("<p class='muted'>Updated %s Central &middot; updates itself every 30 seconds.</p></main>%s</body></html>" % (
        datetime.now(CHI).strftime("%a %-I:%M %p"), live_js))
    return "".join(out)


def render_bot(con, css, name, luck_meter, switch_button, live_js=""):
    """One bot's own page: its score, chart, how bets ended, every bet."""
    import urllib.parse
    if name not in paper.BOTS:
        return "<p>No bot called %s. <a href='/'>Back</a></p>" % esc(name)
    tags.learn_people(con, time.time())
    t = time.time()
    on = name in running_bots(con)
    start = start_of(con, name)
    r = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + name,)).fetchone()
    cash = float(r[0]) if r else 0.0
    held, op = con.execute("SELECT COALESCE(SUM(qty*mark_px),0), COALESCE(SUM(qty*mark_px - cost),0) FROM "
                           "paper_positions WHERE bot=? AND status='open'", (name,)).fetchone()
    total = cash + held - start
    pn = [x[0] for x in con.execute("SELECT pnl FROM paper_positions WHERE bot=? AND status='closed' AND pnl IS NOT "
                                    "NULL ORDER BY closed_ts", (name,))]
    wins = [x for x in pn if x > 0]
    losses = [x for x in pn if x <= 0]
    avg_w = sum(wins) / len(wins) if wins else 0
    avg_l = -sum(losses) / len(losses) if losses else 0
    need = 100.0 * avg_l / (avg_w + avg_l) if wins and losses else None
    fees = con.execute("SELECT COALESCE(SUM(COALESCE(entry_fee,0)+COALESCE(exit_fee,0)),0) FROM paper_positions "
                       "WHERE bot=?", (name,)).fetchone()[0]
    luck = luck_meter(con, name).replace("</tr>", "").replace("<td", "<span").replace("</td>", "</span>")
    back = "/bot?name=" + urllib.parse.quote(name)

    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'>",
           "<title>%s - Poly Desk</title>" % esc(name),
           "<style>%s .chartbox{padding:14px;margin:8px 0 18px} "
           "th.n{text-align:right}</style></head><body>" % css,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a><a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
           "<a href='/prices'>Live prices</a><a href='/check'>Self-check</a></nav>"
           "<span class='muted' id='live' style='margin-left:auto'>live</span></header><main>"]
    out.append("<h2 style='display:flex;align-items:center;gap:10px'>%s %s %s</h2>" % (
        esc(name), "" if on else "<span class='pill'>paused</span>", switch_button(name, on, back)))
    out.append("<p class='muted'>%s</p>" % esc(paper.BOTS.get(name, "")))
    out.append("<div class='cards'>")
    for k, v, c in (("Profit / loss", "%s (%+.1f%%)" % (money(total), 100.0 * total / start if start else 0), cls(total)),
                    ("Wallet now", "$%s" % "{:,.2f}".format(cash + held), ""),
                    ("Finished bets", "%d (%s won)" % (len(pn), ("%.0f%%" % (100.0 * len(wins) / len(pn))) if pn else "-"), ""),
                    ("Needs to win", "-" if need is None else "%.0f%%" % need, ""),
                    ("Open bets (if sold now)", money(op), cls(op)),
                    ("Fees paid", ("-$%.2f" % fees) if fees >= 0.005 else "$0.00", "")):
        out.append("<div class='card'><div class='k'>%s</div><div class='v %s'>%s</div></div>" % (k, c, v))
    out.append("</div><p><b>Luck meter:</b> %s</p>" % luck)

    out.append("<h2>Its P&amp;L % over time</h2>")
    out.append(line_chart(history_points(con, [name], start), 100.0 * total / start if start else 0, start))

    rows = con.execute("SELECT COALESCE(exit_why,'?'), COUNT(*), SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END), "
                       "COALESCE(SUM(pnl),0), COALESCE(SUM(cost),0) FROM paper_positions WHERE bot=? AND "
                       "status='closed' GROUP BY 1 ORDER BY 4", (name,)).fetchall()
    out.append(bucket_table("How its bets ended", "Wins, losses, stop losses, time running out...", rows))

    opn = con.execute("SELECT title, url, side, qty, entry_px, cost, mark_px, opened_ts, why FROM paper_positions "
                      "WHERE bot=? AND status='open' ORDER BY opened_ts DESC", (name,)).fetchall()
    out.append("<h2>Open bets (%d)</h2>" % len(opn))
    if opn:
        out.append("<table><tr><th>Bet</th><th>Side</th><th class='n'>Paid</th><th class='n'>Worth now</th>"
                   "<th class='n'>If sold now</th><th>Opened</th><th>Why</th></tr>")
        for title, url, side, qty, px, cost, mark, ots, why in opn:
            val = (qty or 0) * (mark or 0) - (cost or 0)
            out.append("<tr><td>%s</td><td>%s</td><td class='n'>%.0fc</td><td class='n'>%.0fc</td>"
                       "<td class='n %s'>%s</td><td class='muted'>%s</td><td class='muted'>%s</td></tr>" % (
                           tags.bet_cell(title, url, "", esc, 90) + betsum.summary_html(title, side, esc) + scores.score_html(con, title, None, esc, winning=(mark is not None and mark > 0.52)),
                           esc(side), (px or 0) * 100, (mark or 0) * 100, cls(val), money(val),
                           datetime.fromtimestamp(ots, CHI).strftime("%a %-I:%M %p"), esc((why or "").split("|")[0][:80])))
        out.append("</table>")
    fin = con.execute("SELECT title, url, side, entry_px, exit_px, pnl, closed_ts, exit_why FROM paper_positions "
                      "WHERE bot=? AND status='closed' ORDER BY closed_ts DESC LIMIT 200", (name,)).fetchall()
    out.append("<h2>Finished bets (%d%s)</h2>" % (len(fin), ", newest 200" if len(fin) == 200 else ""))
    if fin:
        out.append("<table><tr><th>Bet</th><th>Side</th><th class='n'>Bought</th><th class='n'>Sold</th>"
                   "<th class='n'>Profit</th><th>Finished</th><th>How it ended</th></tr>")
        for title, url, side, px, xp, pl, cts, why in fin:
            out.append("<tr><td>%s</td><td>%s</td><td class='n'>%.0fc</td><td class='n'>%s</td>"
                       "<td class='n %s'>%s</td><td class='muted'>%s</td><td class='muted'>%s</td></tr>" % (
                           tags.bet_cell(title, url, "", esc, 90) + betsum.summary_html(title, side, esc) +
                           (scores.score_html(con, title, cts - 3 * 3600, esc, winning=(pl or 0) > 0) if cts and time.time() - cts < 3 * 86400 else ""),
                           esc(side), (px or 0) * 100, "-" if xp is None else "%.0fc" % (xp * 100), cls(pl or 0),
                           money(pl or 0), datetime.fromtimestamp(cts, CHI).strftime("%a %-I:%M %p") if cts else "-",
                           esc(why or "")))
        out.append("</table>")
    out.append("</main>%s</body></html>" % live_js)
    return "".join(out)

def _matchup_name(title):
    """'Will Zion ... in LA Lakers vs. NO Pelicans?' -> 'LA Lakers vs NO Pelicans' (as the title writes it)."""
    import lab
    t = re.sub(r"who will win in the upcoming [a-z ]*?event\s*", "", title or "", flags=re.I)
    if t.lower().startswith("will ") and " in " in t.lower():
        t = t[t.lower().rfind(" in ") + 4:]
    m = lab.VS_RE.search(t)
    if not m:
        return None
    clean = lambda x: re.sub(r"^(the|will the)\s+", "", x.strip(), flags=re.I)
    return "%s vs %s" % (clean(m.group(1)), clean(m.group(2)))


def games_block(con, hours=24):
    """Finished bets of the last day grouped by game: the best and worst games for the whole desk."""
    import lab
    since = time.time() - hours * 3600
    rows = con.execute("SELECT bot, title, pnl, closed_ts FROM paper_positions WHERE status='closed' "
                       "AND closed_ts > ? AND (exit_why IS NULL OR exit_why NOT LIKE 'cancelled%%')",
                       (since,)).fetchall()
    games = {}
    for bot, title, pnl, cts in rows:
        key = lab.matchup_key(title)
        if not key:
            continue
        g = games.setdefault(key, {"name": _matchup_name(title) or key[5:].replace(" | ", " vs "),
                                   "pnl": 0.0, "n": 0, "won": 0, "bots": set(), "t": cts or 0})
        g["pnl"] += pnl or 0
        g["n"] += 1
        g["won"] += 1 if (pnl or 0) > 0 else 0
        g["bots"].add(bot)
        g["t"] = max(g["t"], cts or 0)
    if not games:
        return ("<h2>Best and worst games (last 24 hours)</h2><p class='muted'>No finished game bets in the "
                "last 24 hours yet.</p>")
    ranked = sorted(games.values(), key=lambda g: g["pnl"], reverse=True)

    def table(items):
        h = ["<table><tr><th>Game</th><th class='n'>Profit</th><th class='n'>Bets</th><th class='n'>Won</th>"
             "<th>Bots</th></tr>"]
        for g in items:
            h.append("<tr><td><b>%s</b></td><td class='n %s'><b>%s$%.2f</b></td><td class='n'>%d</td>"
                     "<td class='n'>%d</td><td class='muted'>%s</td></tr>" % (
                         esc(g["name"]), "pos" if g["pnl"] >= 0 else "neg", "+" if g["pnl"] >= 0 else "-",
                         abs(g["pnl"]), g["n"], g["won"], esc(", ".join(sorted(g["bots"])))))
        h.append("</table>")
        return "".join(h)

    best = [g for g in ranked if g["pnl"] > 0][:5]
    worst = [g for g in reversed(ranked) if g["pnl"] < 0][:5]
    out = ["<h2>Best and worst games (last 24 hours)</h2><p class='muted'>Every finished bet, all bots, grouped by "
           "the game it was on. %d games in all.</p>" % len(ranked)]
    out.append("<h3>🏆 Best games</h3>" + (table(best) if best else "<p class='muted'>No winning games.</p>"))
    out.append("<h3>💀 Worst games</h3>" + (table(worst) if worst else "<p class='muted'>No losing games.</p>"))
    return "".join(out)
