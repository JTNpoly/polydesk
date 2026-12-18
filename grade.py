"""
Bot Lab report card: is each bot's result a real edge or luck?

For every bot (main and hidden test bots):
  * Luck test: if every price had been fair (no edge at all), how often would luck alone give a result this
    good? Each finished bet is a coin weighted by the price paid; we add them up (normal approximation of the
    10,000-run simulation, same answer, much less work for the server).
  * CLV (closing line value): price paid vs the price right as the game started. Pros' fastest test of skill.
  * Older half vs newer half: a real edge shows up in both.
Plus a REPLAY: the Rise Holder trigger and every test variation re-run over the saved price jumps of the
last weeks (assumes we could buy at the price seen, so it's a bit optimistic).
"""
import math
import re
import os
import sqlite3
import threading
import time
from collections import defaultdict

import paper
import shadow
import tags

_cache = {"t": 0, "html": "", "busy": False, "stage": "", "started": 0, "rows": 0}


_PROGRESS = os.environ.get("GRADE_PROGRESS")      # set when grading runs in its own process


def _report():
    if _PROGRESS:
        try:
            import json
            with open(_PROGRESS, "w") as f:
                json.dump({"stage": _cache["stage"], "rows": _cache["rows"]}, f)
        except Exception:
            pass


def _stage(s):
    _cache["stage"] = s
    _report()


def _phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def luck(rows):
    """rows: (qty, entry_px, cost, pnl). Returns (z, chance luck alone does this well)."""
    exp = var = act = 0.0
    for qty, px, cost, pnl in rows:
        if not qty or px is None or not (0 < px < 1):
            continue
        exp += qty * px - cost
        var += qty * qty * px * (1 - px)
        act += pnl or 0
    if var <= 0:
        return 0.0, 1.0
    z = (act - exp) / math.sqrt(var)
    return z, 1 - _phi(z)


def verdict(n, z, p_luck, clv_n, clv_t, roi):
    if n < 30:
        return "muted", "too few bets yet"
    if z <= -2:
        return "neg", "losing for real (not just bad luck)"
    clv_ok = clv_n < 20 or clv_t > 1.0
    if p_luck <= 0.02 and clv_ok and roi > 0:
        return "pos", "likely a REAL edge"
    if p_luck <= 0.10 and roi > 0:
        return "pos", "promising: keep watching"
    if clv_n >= 30 and clv_t >= 2 and roi <= 0:
        return "pos", "beats the closing price, results should follow"
    return "muted", "could be luck either way"


def _book_edges(con, bcon, bot):
    """Cents the sportsbooks' fair price (no vig, at the close) was above what the bot paid, for 'who wins' bets."""
    if bcon is None:
        return []
    import betsum
    import booklines
    out = []
    for title, side, px, opened in con.execute(
            "SELECT title, side, entry_px, opened_ts FROM paper_positions WHERE bot=? AND entry_px IS NOT NULL "
            "AND (exit_why IS NULL OR exit_why NOT LIKE 'cancelled%%')", (bot,)):
        m = re.match(r"^(.+) to win$", betsum.summary(title, side) or "")
        if not m or not opened:
            continue
        try:
            fair = booklines.fair_price(bcon, title, m.group(1), opened)
        except Exception:
            fair = None
        if fair is not None:
            out.append((fair - px) * 100)
    return out


def bot_rows(con, label, bcon=None):
    out = []
    bots = [r[0] for r in con.execute("SELECT DISTINCT bot FROM paper_positions")]
    has_close = "close_px" in [r[1] for r in con.execute("PRAGMA table_info(paper_positions)")]
    for bot in bots:
        rows = con.execute(
            "SELECT qty, entry_px, cost, pnl, closed_ts, %s FROM paper_positions WHERE bot=? AND status='closed' "
            "AND pnl IS NOT NULL AND (exit_why IS NULL OR exit_why NOT LIKE 'cancelled%%') ORDER BY closed_ts"
            % ("close_px, side" if has_close else "NULL, side"), (bot,)).fetchall()
        n = len(rows)
        if not n:
            continue
        pnl = sum(r[3] for r in rows)
        staked = sum(r[2] for r in rows) or 1
        z, p_luck = luck([(r[0], r[1], r[2], r[3]) for r in rows])
        half = n // 2
        first = sum(r[3] for r in rows[:half]) / max(sum(r[2] for r in rows[:half]), 1)
        second = sum(r[3] for r in rows[half:]) / max(sum(r[2] for r in rows[half:]), 1)
        clv = [(r[5] - r[1]) * 100 for r in rows if r[5] is not None and r[1] is not None]
        if has_close:     # open bets that already reached game time count for CLV too
            clv += [(r[0] - r[1]) * 100 for r in con.execute(
                "SELECT close_px, entry_px FROM paper_positions WHERE bot=? AND status='open' AND close_px IS NOT NULL",
                (bot,))]
        cn = len(clv)
        cm = sum(clv) / cn if cn else 0.0
        csd = math.sqrt(sum((c - cm) ** 2 for c in clv) / (cn - 1)) if cn > 1 else 0
        ct = cm / (csd / math.sqrt(cn)) if csd > 0 else 0.0
        live_bot = bot.startswith("Lab: LIVE")      # bought mid-game: a before-game price isn't a fair yardstick
        be = [] if live_bot else _book_edges(con, bcon, bot)
        if live_bot:
            cn, cm, ct = 0, 0.0, 0.0
        out.append({"book_n": len(be), "book": sum(be) / len(be) if be else 0.0,
                    "bot": bot, "where": label, "n": n, "won": sum(1 for r in rows if r[3] > 0), "pnl": pnl,
                    "roi": pnl / staked, "z": z, "p": p_luck, "first": first, "second": second,
                    "clv_n": cn, "clv": cm, "clv_t": ct})
    return out


def replay(con, days=30):
    """Re-run the Rise Holder trigger and its variations over saved price jumps (first chance per game)."""
    import lab
    rows = con.execute(
        "SELECT s.ts, s.slug, s.title, s.direction, s.move_cents, s.bid0, s.ask0, s.fee_coef, m.settle, m.last_seen "
        "FROM signals s JOIN markets m ON m.slug=s.slug WHERE s.ts > ? AND s.kind='line move' "
        "AND lower(s.category)='sports' AND abs(s.move_cents) >= 5 AND s.ask0 - s.bid0 <= 0.0101 "
        "AND s.tag NOT LIKE 'jumped to 50c%%' AND m.settle IS NOT NULL ORDER BY s.ts",
        (time.time() - days * 86400,))            # read one row at a time: a full list used too much memory
    taken = defaultdict(set)
    bets = defaultdict(list)
    n_moves = 0
    for i, (ts, slug, title, d, mv, bid, ask, coef, settle, last_seen) in enumerate(rows):
        n_moves += 1
        if i % 500 == 0:
            _cache["rows"] = n_moves
            if i % 5000 == 0:
                _report()
            time.sleep(0.01)
        if not title or paper.COIN_FLIP_WORDS.search(title) or not paper.one_game(title):
            continue
        left = (last_seen or 0) - ts                     # market disappeared ~ when the game ended
        if not (3 * 3600 <= left <= 3 * 86400):          # game not started yet, and done within 3 days
            continue
        hrs = left / 3600 - 2.5                          # rough hours until the start
        game = lab.matchup_key(title) or slug
        base = {"sport": (tags.tag_of(title, slug) or ("Other",))[0], "move": abs(mv),
                "kind": shadow._market_kind(title), "hrs": hrs}
        for how in ("follow", "fade"):
            yes = (d > 0) if how == "follow" else (d < 0)
            price = ask if yes else 1 - bid
            if not (0.02 <= price <= 0.98):
                continue
            won_px = settle if yes else 1 - settle
            fee = (coef or 0.11) * price * (1 - price)
            qty = 10.0 / (price + fee)
            pnl = qty * won_px - 10.0
            f = dict(base, price=price)
            names = ["Rise Holder (replay)"] if how == "follow" else []
            names += [n for n, h, rule in shadow.VARIANTS if h == how and rule(f)]
            for nme in names:
                if game in taken[nme]:
                    continue                             # one bet per game, like the live bots
                taken[nme].add(game)
                bets[nme].append((qty, price, 10.0, pnl))
    out = []
    for nme, rs in bets.items():
        n = len(rs)
        pnl = sum(r[3] for r in rs)
        z, p_luck = luck(rs)
        half = n // 2
        out.append({"bot": nme, "where": "replay", "n": n, "won": sum(1 for r in rs if r[3] > 0), "pnl": pnl,
                    "roi": pnl / (10.0 * n), "z": z, "p": p_luck,
                    "first": sum(r[3] for r in rs[:half]) / max(10.0 * half, 1),
                    "second": sum(r[3] for r in rs[half:]) / max(10.0 * (n - half), 1),
                    "clv_n": 0, "clv": 0.0, "clv_t": 0.0})
    return out, n_moves


def _replay_word(cls, word):
    if "REAL" in word:
        return "pos", "promising in replay: test live"
    if "watching" in word:
        return "muted", "maybe: test live"
    return cls, word


def _price_check(r):
    """One 'price check' number: sportsbooks if we have enough of them, else CLV. (cls, text)"""
    if r.get("book_n", 0) >= 5:
        return ("pos" if r["book"] >= 0 else "neg"), "%+.1fc books" % r["book"]
    if r.get("clv_n", 0) >= 10:
        return ("pos" if r["clv"] >= 0 else "neg"), "%+.1fc CLV" % r["clv"]
    return "muted", "-"


def _table(rows, esc, show_clv=True):
    """Live tables (show_clv=True): 8 plain columns. Replay (show_clv=False): what-if, no dollar amounts."""
    if show_clv:
        h = ["<table><tr><th>Bot</th><th class='n'>Bets</th><th class='n'>Won</th><th class='n'>Profit</th>"
             "<th class='n'>Return</th><th class='n'>Chance it's luck</th><th class='n'>Price check</th>"
             "<th>Verdict</th></tr>"]
    else:
        h = ["<table><tr><th>Idea</th><th class='n'>What-if bets</th><th class='n'>What-if return</th>"
             "<th>Verdict</th></tr>"]
    for r in rows:
        cls, word = verdict(r["n"], r["z"], r["p"], r["clv_n"], r["clv_t"], r["roi"])
        if r["where"] == "replay":
            cls, word = _replay_word(cls, word)
        halves = "Older half %+.1f%%, newer half %+.1f%%" % (100 * r["first"], 100 * r["second"])
        luck = ("%.0f%%" % (100 * r["p"])) if r["p"] >= 0.01 else "under 1%"
        name = esc(r["bot"].replace("Lab: ", ""))
        if show_clv:
            pc_cls, pc = _price_check(r)
            tip = "CLV: %s · Books: %s" % (
                ("%+.1fc over %d bets" % (r["clv"], r["clv_n"])) if r.get("clv_n") else "none yet",
                ("%+.1fc over %d bets" % (r["book"], r["book_n"])) if r.get("book_n") else "none yet")
            h.append("<tr><td>%s</td><td class='n'>%d</td><td class='n'>%.0f%%</td><td class='n %s'>%s$%.2f</td>"
                     "<td class='n %s' title='%s'>%+.1f%%</td><td class='n'>%s</td>"
                     "<td class='n %s' title='%s'>%s</td><td class='%s' title='%s'><b>%s</b></td></tr>" % (
                         name, r["n"], 100.0 * r["won"] / r["n"], "pos" if r["pnl"] >= 0 else "neg",
                         "+" if r["pnl"] >= 0 else "-", abs(r["pnl"]), "pos" if r["roi"] >= 0 else "neg",
                         halves, 100 * r["roi"], luck, pc_cls, esc(tip), pc, cls, halves, word))
        else:
            h.append("<tr><td>%s</td><td class='n'>%d</td><td class='n %s' title='%s'>%+.1f%%</td>"
                     "<td class='%s'><b>%s</b></td></tr>" % (
                         name, r["n"], "pos" if r["roi"] >= 0 else "neg", halves, 100 * r["roi"], cls, word))
    h.append("</table>")
    return "".join(h)


def top_picks(rows, esc, replay_rows=()):
    """Plain-words box: which bots look most promising, judged strictly (with ~80 bots, some get lucky)."""
    def ok_halves(r):
        return r["first"] > 0 and r["second"] > 0
    def price_ok(r):           # if we have CLV or sportsbook data, it must not be negative
        bad = (r.get("clv_n", 0) >= 10 and r["clv"] < 0) or (r.get("book_n", 0) >= 10 and r.get("book", 0) < 0)
        return not bad
    rows = [r for r in rows if r["where"] != "replay"]      # only bets made with real order books count
    strong = [r for r in rows if r["n"] >= 50 and r["p"] < 0.01 and r["pnl"] > 0 and ok_halves(r) and price_ok(r)]
    watch = [r for r in rows if r not in strong and r["n"] >= 20 and r["p"] < 0.15 and r["pnl"] > 0
             and ok_halves(r) and price_ok(r)]
    strong.sort(key=lambda r: r["p"])
    watch.sort(key=lambda r: r["p"])
    picks = [("Looking real", r) for r in strong[:3]] + [("Worth watching", r) for r in watch[:3 - min(3, len(strong))]]
    ideas = [r for r in replay_rows if r["n"] >= 50 and r["p"] < 0.01 and r["first"] > 0 and r["second"] > 0]
    ideas.sort(key=lambda r: r["p"])
    out = ["<div class='card' style='margin:12px 0;border-left:4px solid #2da44e'><div class='k'>Top picks right now</div>"]
    if not picks:
        out.append("<p style='margin:6px 0'>No bot has earned a spot yet. That's normal early on: a bot needs about "
                   "20+ finished bets, a profit in both its older and newer half, and a low chance it's luck.</p>")
    else:
        out.append("<ol style='margin:6px 0 4px 18px;padding:0'>")
        for label, r in picks:
            where = {"main": "your bot", "test": "hidden test bot", "replay": "replay only (not proven live)"}[r["where"]]
            extra = []
            if r.get("clv_n"):
                extra.append("CLV %+.1fc" % r["clv"])
            if r.get("book_n"):
                extra.append("books say %+.1fc" % r["book"])
            out.append("<li style='margin:4px 0'><b>%s</b> (%s): <b>%s</b>. %d finished bets, %s$%.2f (%+.1f%%), "
                       "%s chance it's luck%s.</li>" % (
                           esc(r["bot"].replace("Lab: ", "")), where, label, r["n"], "+" if r["pnl"] >= 0 else "-",
                           abs(r["pnl"]), 100 * r["roi"],
                           ("%.0f%%" % (100 * r["p"])) if r["p"] >= 0.01 else "under 1%",
                           (", " + ", ".join(extra)) if extra else ""))
        out.append("</ol>")
    if ideas:
        out.append("<p style='margin:8px 0 2px'><b>Ideas to test live</b> (good in the replay, not proven with real "
                   "order books yet): %s</p>" % ", ".join(esc(r["bot"].replace("Lab: ", "")) for r in ideas[:5]))
    out.append("<p class='muted' style='font-size:12px;margin:4px 0 0'>Strict on purpose: with this many bots, a few "
               "will look great by luck. Real money only after a bot stays here for 100+ bets.</p></div>")
    return "".join(out)


def build(main_path, shadow_path, css, esc):
    t0 = time.time()
    bpath = os.path.join(os.path.dirname(os.path.abspath(main_path)), "books.db")
    bcon = sqlite3.connect(bpath, timeout=30) if os.path.exists(bpath) else None
    con = sqlite3.connect(main_path, timeout=30)
    try:
        _stage("grading your bots")
        main = bot_rows(con, "main", bcon)
        _stage("replaying saved price jumps")
        rep, n_moves = replay(con)
    finally:
        con.close()
    try:
        _stage("grading the hidden test bots")
        scon = sqlite3.connect(shadow_path, timeout=30)
        shadow = bot_rows(scon, "test", bcon)
        scon.close()
    except Exception:
        shadow = []
    key = lambda r: (r["p"], -r["roi"])
    out = ["<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
           "initial-scale=1'><title>Bot report card - Poly Desk</title><style>%s th.n,td.n{text-align:right}</style>"
           "</head><body><header><h1>Poly Desk</h1><nav><a href='/'>Dashboard</a><a href='/pnl'>P&amp;L</a>"
           "<a href='/schedule'>Bet schedule</a><a href='/edge'>Edge Finder</a><a href='/lab'>Bot Lab</a>"
           "<a href='/check'>Self-check</a></nav></header><main>" % css,
           "<h2>Bot report card</h2>",
           "<p class='muted'>Which bots are actually good and which just got lucky. Hover any number for details. "
           "Built in %.0fs.</p>" % (time.time() - t0)]
    if bcon is not None:
        bcon.close()
    out.append("<details class='paused'><summary>What the columns mean</summary><div class='note'>"
               "<b>Chance it's luck</b>: how often pure luck would give results this good. Under 2% means "
               "probably real skill.<br><b>Price check</b>: did the bot get good prices? \"books\" = cents better "
               "than DraftKings and FanDuel's fair price; \"CLV\" = cents better than the price right before the "
               "game. Positive is good. In-game bots don't get one.<br><b>Verdict</b>: also checks that the bot made "
               "money in both its older and newer bets (hover to see).</div></details>")
    out.append(top_picks(main + shadow, esc, rep))
    out.append("<h2>Your bots</h2>" + _table(sorted(main, key=key), esc))
    enough = [r for r in shadow if r["n"] >= 20]
    few = [r for r in shadow if r["n"] < 20]
    out.append("<h2>Hidden test bots</h2><p class='muted'>Fake money, not on Home. Only bots with 20+ finished "
               "bets are shown here.</p>")
    out.append(_table(sorted(enough, key=key), esc) if enough else
               "<p class='muted'>None has 20 finished bets yet.</p>")
    if few:
        out.append("<details class='paused'><summary>Test bots with fewer than 20 bets (%d)</summary>%s</details>"
                   % (len(few), _table(sorted(few, key=key), esc)))
    out.append("<details class='paused' style='margin-top:24px'><summary>Ideas list: what-if replay "
               "(not real bets, no money involved)</summary><p class='muted'>Each idea re-run on %d saved price "
               "jumps as if a bot had existed then. It's too optimistic (it assumes every bet got filled), so it "
               "only suggests ideas to test live.</p>%s</details>" % (n_moves, _table(sorted(rep, key=key), esc,
                                                                                       show_clv=False)))
    out.append("</main></body></html>")
    return "".join(out)


def _disk(main_path):
    return os.path.join(os.path.dirname(os.path.abspath(main_path)), "botlab_cache.html")


def _worker(main_path, shadow_path, css, esc):
    """Grade in a separate process: its memory use can't make the robot restart, and it's freed when done."""
    import subprocess
    import sys
    out = _disk(main_path)
    env = dict(os.environ, GRADE_PROGRESS=out + ".progress")
    try:
        r = subprocess.run([sys.executable, os.path.abspath(__file__), main_path, shadow_path, out + ".new"],
                           env=env, capture_output=True, text=True, timeout=1800,
                           preexec_fn=lambda: os.nice(10), cwd=os.path.dirname(os.path.abspath(__file__)))
        if r.returncode == 0 and os.path.exists(out + ".new"):
            os.replace(out + ".new", out)
            with open(out) as f:
                html = f.read()
        else:
            html = "<p>Bot Lab error (tell Claude): %s</p>" % esc((r.stderr or "no output")[-600:])
    except subprocess.TimeoutExpired:
        html = "<p>Bot Lab took over 30 minutes and was stopped (tell Claude).</p>"
    except Exception as e:
        html = "<p>Bot Lab error (tell Claude): %s</p>" % esc(e)
    _cache.update(t=time.time(), html=html, busy=False, stage="")


def _live_progress(main_path):
    try:
        import json
        with open(_disk(main_path) + ".progress") as f:
            d = json.load(f)
        _cache["stage"], _cache["rows"] = d.get("stage") or _cache["stage"], d.get("rows") or 0
    except Exception:
        pass


def render(main_path, shadow_path, css, esc):
    now = time.time()
    if _cache["busy"] and now - _cache["started"] > 1800:
        _cache["busy"] = False                           # a grading run that died: start a new one
    if (now - _cache["t"] > 900 or not _cache["html"]) and not _cache["busy"]:
        _cache.update(busy=True, started=now, stage="starting", rows=0)
        threading.Thread(target=_worker, args=(main_path, shadow_path, css, esc), daemon=True).start()
    if _cache["busy"]:
        _live_progress(main_path)
    if not _cache["html"]:
        try:
            p = _disk(main_path)
            if now - os.path.getmtime(p) < 3 * 86400:
                with open(p) as f:
                    old = f.read()
                note = ("<div class='card' style='margin:10px 0'>Showing the last report card (from %.0f min ago) "
                        "while a fresh one is built. Step now: %s.</div>" % (
                            (now - os.path.getmtime(p)) / 60, esc(_cache["stage"] or "starting")))
                return old.replace("<main>", "<main>" + note, 1)
        except Exception:
            pass
        return ("<!doctype html><html><head><meta charset='utf-8'><meta http-equiv='refresh' content='30'>"
                "<style>%s</style></head><body><main>"
                "<h2>Bot Lab</h2><p>Grading every bot in the background. This page refreshes itself.</p>"
                "<p class='muted'>Step now: <b>%s</b> · running %.0f min · %d saved price jumps read so far</p>"
                "</main></body></html>" % (css, esc(_cache["stage"] or "starting"),
                                           (now - _cache["started"]) / 60 if _cache["started"] else 0,
                                           _cache["rows"]))
    return _cache["html"]


if __name__ == "__main__":
    # python3 grade.py lab.db shadow.db out.html  (run by _worker in its own process)
    import html as _html
    import sys
    import lab as _lab
    _page = build(sys.argv[1], sys.argv[2], _lab.CSS, _html.escape)
    with open(sys.argv[3], "w") as _f:
        _f.write(_page)
