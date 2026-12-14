"""
Edge Finder: replays everything the robot has saved and tests many simple betting rules at once.

Two kinds of saved data:
  1. price moves  (signals table): a market's price jumped; we know the price right then.
  2. price photos (price_photos table): every few hours, a quick photo of each live market's price.
Both are matched to how the market ended (markets.settle = 1 YES won, 0 NO won).

For each rule we "bet $10" on every match (one bet per market per rule), pay the real fee,
and see how it would have done. Rules are checked on the older 70% of the data ("found") and
again on the newest 30% ("checked"): a real edge should hold up in both.
"""
import math
import sqlite3
import threading
import time
from collections import defaultdict

import tags

STAKE = 10.0
_cache = {"t": 0, "html": "", "busy": False}

PRICE_BUCKETS = [(0.02, 0.10, "2-10c"), (0.10, 0.25, "10-25c"), (0.25, 0.40, "25-40c"), (0.40, 0.60, "40-60c"),
                 (0.60, 0.75, "60-75c"), (0.75, 0.90, "75-90c"), (0.90, 0.98, "90-98c")]
MOVE_BUCKETS = [(0, 5, "small move (<5c)"), (5, 10, "move 5-10c"), (10, 1000, "big move (10c+)")]
HOURS_BUCKETS = [(0, 6, "under 6h to go"), (6, 24, "6-24h to go"), (24, 72, "1-3 days to go"),
                 (72, 1e9, "3+ days to go")]


def _bucket(x, buckets):
    for lo, hi, name in buckets:
        if lo <= x < hi:
            return name
    return None


def _fee(price, coef):
    return (coef or 0.11) * price * (1 - price)


def _result(price, won, coef):
    """Profit of a $10 bet bought at price (side wins -> pays $1 per contract)."""
    contracts = STAKE / (price + _fee(price, coef))
    return contracts * (1.0 if won else 0.0) - STAKE


def _sport(title, slug):
    t = tags.tag_of(title or "", slug or "")
    return t[0] if t else "Other"


class _Bets:
    """Keeps only the first chance per market per rule (all that scoring needs), so memory stays small."""

    def __init__(self):
        self.by_rule = defaultdict(dict)

    def append(self, item):
        names, slug, ts, price, won, coef = item
        for n in names:
            cur = self.by_rule[n].get(slug)
            if cur is None or ts < cur[0]:
                self.by_rule[n][slug] = (ts, price, won, coef)


def collect(con, days=21):
    """Returns the first chance per market per rule, grouped by rule."""
    bets = _Bets()
    since = time.time() - days * 86400
    sports = {}

    def _sport(title, slug):          # one label per market (not per row): much faster
        if slug not in sports:
            t = tags.tag_of(title or "", slug or "")
            sports[slug] = t[0] if t else "Other"
        return sports[slug]
    # 1. price moves: follow the move or fade it
    rows = con.execute(
        "SELECT s.ts, s.slug, s.title, s.direction, s.move_cents, s.bid0, s.ask0, s.fee_coef, m.settle "
        "FROM signals s JOIN markets m ON m.slug = s.slug "
        "WHERE s.ts > ? AND m.settle IS NOT NULL AND (m.settle <= 0.02 OR m.settle >= 0.98) "
        "AND s.bid0 > 0 AND s.ask0 < 1 AND s.ask0 - s.bid0 <= 0.06", (since,))
    for i, (ts, slug, title, direction, move, bid, ask, coef, settle) in enumerate(rows):
        if i % 500 == 0:
            time.sleep(0.01)          # let the website and the bots take turns while this runs
        sport = _sport(title, slug)
        yes_won = settle >= 0.98
        mb = _bucket(abs(move or 0), MOVE_BUCKETS)
        for how in ("follow", "fade"):
            buy_yes = (direction or 0) > 0 if how == "follow" else (direction or 0) < 0
            price = ask if buy_yes else 1 - bid
            pb = _bucket(price, PRICE_BUCKETS)
            if not pb:
                continue
            won = yes_won if buy_yes else not yes_won
            what = "%s the price jump" % ("Follow" if how == "follow" else "Bet against")
            names = ["%s · %s" % (what, sport),
                     "%s · %s · paying %s" % (what, sport, pb),
                     "%s · %s · %s" % (what, sport, mb),
                     "%s · any sport · paying %s" % (what, pb)]
            bets.append((names, slug, ts, price, won, coef))
    # 2. price photos: buy YES or NO at a price level, by sport and time to go
    try:
        rows = con.execute(
            "SELECT p.ts, p.slug, p.title, p.bid, p.ask, p.hours_left, p.fee_coef, m.settle "
            "FROM price_photos p JOIN markets m ON m.slug = p.slug "
            "WHERE p.ts > ? AND m.settle IS NOT NULL AND (m.settle <= 0.02 OR m.settle >= 0.98)",
            (since,))
    except Exception:
        rows = []
    for i, (ts, slug, title, bid, ask, hours, coef, settle) in enumerate(rows):
        if i % 500 == 0:
            time.sleep(0.01)
        sport = _sport(title, slug)
        yes_won = settle >= 0.98
        hb = _bucket(hours if hours is not None else 1e9, HOURS_BUCKETS) if hours is not None else None
        for buy_yes in (True, False):
            price = ask if buy_yes else 1 - bid
            pb = _bucket(price, PRICE_BUCKETS)
            if not pb:
                continue
            won = yes_won if buy_yes else not yes_won
            kind = "favorite" if price >= 0.5 else "underdog"
            names = ["Buy the %s · %s · paying %s" % (kind, sport, pb),
                     "Buy the %s · any sport · paying %s" % (kind, pb)]
            if hb:
                names.append("Buy the %s · %s · paying %s · %s" % (kind, sport, pb, hb))
            bets.append((names, slug, ts, price, won, coef))
    return bets


def score(bets):
    """One bet per market per rule, split old 70% / new 30%."""
    by_rule = bets.by_rule
    out = []
    for rule, markets in by_rule.items():
        items = sorted(markets.values())
        n = len(items)
        if n < 30:
            continue
        cut = int(n * 0.7)
        res = [_result(p, w, c) for _, p, w, c in items]
        old, new = res[:cut], res[cut:]
        total = sum(res)
        mean = total / n
        sd = math.sqrt(sum((r - mean) ** 2 for r in res) / (n - 1)) if n > 1 else 0
        t = mean / (sd / math.sqrt(n)) if sd > 0 else 0
        out.append({"rule": rule, "n": n, "won": sum(1 for _, _, w, _ in items if w), "total": total,
                    "roi": mean / STAKE, "t": t, "old": sum(old) / max(len(old), 1) / STAKE,
                    "new": sum(new) / max(len(new), 1) / STAKE,
                    "avg_price": sum(p for _, p, _, _ in items) / n})
    out.sort(key=lambda r: r["t"], reverse=True)
    return out


def verdict(r):
    if r["t"] >= 2.5 and r["old"] > 0 and r["new"] > 0:
        return "pos", "looks like a real edge"
    if r["t"] >= 1.5 and r["old"] > 0 and r["new"] > 0:
        return "pos", "promising, needs more bets"
    if r["t"] <= -2.5:
        return "neg", "reliably loses (do the opposite?)"
    return "muted", "could be luck"


def build(con, css, esc=str):
    """Heavy: run in the background only."""
    t0 = time.time()
    try:
        n_moves = con.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
        n_photos = con.execute("SELECT COUNT(*) FROM price_photos").fetchone()[0]
    except Exception:
        n_moves, n_photos = 0, 0
    rules = score(collect(con))
    secs = time.time() - t0

    def row(r):
        cls, word = verdict(r)
        return ("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%.0f%%</td><td class='n'>%.0fc</td>"
                "<td class='n %s'><b>%+.1f%%</b></td><td class='n %s'>%s$%.0f</td>"
                "<td class='n'>%+.1f%% / %+.1f%%</td><td class='%s'>%s</td></tr>" % (
                    esc(r["rule"]), r["n"], 100.0 * r["won"] / r["n"], r["avg_price"] * 100,
                    "pos" if r["roi"] >= 0 else "neg", 100 * r["roi"],
                    "pos" if r["total"] >= 0 else "neg", "+" if r["total"] >= 0 else "-", abs(r["total"]),
                    100 * r["old"], 100 * r["new"], cls, word))

    head = ("<table><tr><th>Rule</th><th class='n'>Bets</th><th class='n'>Won</th><th class='n'>Avg price</th>"
            "<th class='n'>Return after fees</th><th class='n'>Profit at $10/bet</th>"
            "<th class='n'>Older / newer data</th><th>Verdict</th></tr>")
    best = [r for r in rules if r["roi"] > 0][:25]
    worst = sorted([r for r in rules if r["roi"] < 0], key=lambda r: r["t"])[:10]
    out = ["<!doctype html><html><head><meta charset='utf-8'>",
           "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Edge Finder - Poly Desk</title>",
           "<style>%s th.n,td.n{text-align:right}</style></head><body>" % css,
           "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a>"
           "<a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a><a href='/prices'>Live prices</a>"
           "<a href='/check'>Self-check</a></nav></header><main>",
           "<h2>Edge Finder</h2>",
           "<p class='muted'>Replays everything saved (%d price moves, %d price photos) against how each market "
           "ended, and tests %d betting rules at once: $10 per bet, real fees, one bet per market per rule. "
           "<b>Older / newer data</b>: a real edge makes money in both halves. Testing many rules means a few "
           "will look good by luck, so a rule must earn <b>\"looks like a real edge\"</b> before it becomes a bot. "
           "Refreshes every 30 min (took %.1fs).</p>" % (n_moves, n_photos, len(rules), secs)]
    out.append("<h3>🏆 Best rules</h3>" + (head + "".join(row(r) for r in best) + "</table>" if best else
               "<p class='muted'>Not enough finished markets yet (each rule needs 30+). Check back in a day or two "
               "as more games finish.</p>"))
    out.append("<h3>💀 Worst rules</h3><p class='muted'>Reliable losers are useful too: betting the other side "
               "can be an edge.</p>" + (head + "".join(row(r) for r in worst) + "</table>" if worst else ""))
    try:
        import hunches
        out.insert(5, hunches.render_block(con, esc))
    except Exception as e:
        out.append("<p class='muted'>Hunches: error (%s)</p>" % esc(e))
    out.append("</main>")
    return "".join(out)


def _worker(db_path, css, esc):
    try:
        con = sqlite3.connect(db_path, timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        try:
            html = build(con, css, esc)
        finally:
            con.close()
        _cache.update(t=time.time(), html=html)
    except Exception as e:
        _cache.update(t=time.time(), html="<p class='muted'>Edge Finder error (tell Claude): %s</p>" % esc(e))
    finally:
        _cache["busy"] = False


def render(con, css, live_js="", esc=str, db_path=None):
    """Instant: shows the last result; refreshes it in the background at most once an hour."""
    stale = time.time() - _cache["t"] > 3600 or not _cache["html"]
    if stale and not _cache["busy"] and db_path:
        _cache["busy"] = True
        threading.Thread(target=_worker, args=(db_path, css, esc), daemon=True).start()
    body = _cache["html"] or ("<!doctype html><html><head><meta charset='utf-8'><style>%s</style></head><body>"
                              "<header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
                              "</nav></header><main><h2>Edge Finder</h2><p>Crunching the numbers in the background. "
                              "This takes a few minutes after a restart: come back and refresh in 5 minutes. "
                              "The rest of the site keeps working meanwhile.</p></main>" % css)
    note = ("<p class='muted' style='margin:8px 0'>Updated %d min ago%s.</p>" % (
        (time.time() - _cache["t"]) / 60, " (a fresh update is being worked on)" if _cache["busy"] else "")
        if _cache["html"] else "")
    return body.replace("<h2>Edge Finder</h2>", "<h2>Edge Finder</h2>" + note, 1) + "</body></html>"
