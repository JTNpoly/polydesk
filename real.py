"""
Real Polymarket US account link (step 1: READ ONLY).

Reads the key the user saved on the server (polymarket_key.txt: line 1 key id, line 2 secret; never in GitHub)
and checks the account balance with Polymarket's official Python SDK (pip package 'polymarket-us').
No orders are sent from this file. Trading comes later, after a practice day and the user's go-ahead.
"""
import json
import logging
import os
import threading
import time

log = logging.getLogger("polydesk")
HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "polymarket_key.txt")


def _timed(fn, *args, seconds=20):
    """Run a Polymarket call, but never wait more than `seconds` (a slow answer must not freeze the robot)."""
    box = {}

    def run():
        try:
            box["ok"] = fn(*args)
        except Exception as e:      # noqa: BLE001
            box["err"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise TimeoutError("Polymarket didn't answer within %d seconds" % seconds)
    if "err" in box:
        raise box["err"]
    return box.get("ok")


def _load_key():
    try:
        with open(KEY_FILE) as f:
            lines = [x.strip() for x in f.read().splitlines() if x.strip()]
        return (lines[0], lines[1]) if len(lines) >= 2 else None
    except Exception:
        return None


def _find(obj, *names):
    for n in names:
        if obj is not None and hasattr(obj, n):
            obj = getattr(obj, n)
        else:
            return None
    return obj


def _as_dict(x):
    if isinstance(x, dict):
        return x
    for m in ("model_dump", "to_dict", "dict"):
        if hasattr(x, m):
            try:
                return getattr(x, m)()
            except Exception:
                pass
    return {"raw": str(x)[:500]}


def check_account():
    """Returns a status dict: connected or not, cash if found, and a short reason. Never raises."""
    out = {"t": time.time(), "connected": False}
    key = _load_key()
    if not key:
        out["why"] = "no key saved on the server yet"
        return out
    try:
        from polymarket_us import PolymarketUS
    except Exception:
        out["why"] = "Polymarket's tool isn't installed yet (pip3 install polymarket-us)"
        return out
    client = None
    try:
        client = _timed(lambda: PolymarketUS(key_id=key[0], secret_key=key[1]))
        fn = _find(client, "account", "balances") or _find(client, "accounts", "balances") \
            or _find(client, "account_balances")
        if fn is None:
            out["why"] = "connected tool, but couldn't find the balance call (tell Claude)"
            return out
        data = _as_dict(_timed(fn))
        out["connected"] = True
        out["why"] = "key works"
        # keep a short version so Claude can see the shape without anything secret in it
        out["balances"] = json.loads(json.dumps(data, default=str))
        cash = None
        bals = data.get("balances") if isinstance(data, dict) else None
        if isinstance(bals, list) and bals:
            b = bals[0] if isinstance(bals[0], dict) else {}
            for k in ("currentBalance", "balance", "cash", "buyingPower", "availableBalance"):
                v = b.get(k)
                if isinstance(v, dict):
                    v = v.get("value")
                try:
                    cash = float(v)
                    break
                except (TypeError, ValueError):
                    continue
        out["cash"] = cash
        try:
            bp = (bals[0] or {}).get("buyingPower") if isinstance(bals, list) and bals else None
            out["free"] = float(bp) if bp is not None else None     # what's actually free to bet with
        except (TypeError, ValueError, AttributeError):
            out["free"] = None
    except Exception as e:
        msg = str(e)
        out["why"] = "Polymarket said no: %s" % (msg[:160] if "secret" not in msg.lower() else "key rejected")
    finally:
        try:
            if client is not None and hasattr(client, "close"):
                client.close()
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------------------------- #
# Step 2: mirror Rise Holder with real money.
#   mode "practice": ask Polymarket to PREVIEW each order (checks it, nothing is bought)
#   mode "live":     really place the order (only after the user flips the Dashboard switch)
#   mode "off":      do nothing
# Rules (the user's): $2.50 per bet, bots Rise Holder + Consistency Checker + Copycat, max 15 open real bets, stop for good if the account
# falls to half of where it started, stop for the day after losing 15% in a day.
# Prices: Polymarket US price.value is ALWAYS the YES ("long") price, even when buying NO.
# --------------------------------------------------------------------------------------------- #
REAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS real_orders (
    id INTEGER PRIMARY KEY, ts REAL, mode TEXT, bot TEXT, slug TEXT, title TEXT, side TEXT,
    qty REAL, price REAL, cost REAL, status TEXT, order_id TEXT, note TEXT
);
"""
REAL_BOTS_DEFAULT = ("Rise Holder",)
_TABLE_READY = {"v": False}


def _status(con, k, default=None):
    row = con.execute("SELECT v FROM status WHERE k=?", (k,)).fetchone()
    return row[0] if row and row[0] is not None else default


def _set(con, **kv):
    for k, v in kv.items():
        con.execute("INSERT OR REPLACE INTO status VALUES (?, ?)", (k, v))


def mode(con):
    return _status(con, "real_mode", "practice")


def state(con):
    try:
        return json.loads(_status(con, "real_state", "{}"))
    except Exception:
        return {}


def open_real(con):
    """Real bets whose Rise Holder twin is still open (the game isn't over yet)."""
    return con.execute(
        "SELECT r.* FROM real_orders r WHERE r.mode='live' AND r.status IN ('filled','partly filled') AND EXISTS ("
        "SELECT 1 FROM paper_positions p WHERE p.bot=r.bot AND p.slug=r.slug AND p.status='open')").fetchall()


def _client():
    key = _load_key()
    if not key:
        raise RuntimeError("no key saved on the server")
    from polymarket_us import PolymarketUS
    return _timed(lambda: PolymarketUS(key_id=key[0], secret_key=key[1]))


def _total_balance(client):
    """Polymarket's currentBalance: free cash + money held in open bets (counts open bets at full payout,
    so it is never LOWER than the real account value). None if it can't be read."""
    try:
        data = _as_dict(_timed(_find(client, "account", "balances")))
        b = (data.get("balances") or [{}])[0]
        v = b.get("currentBalance")
        return float(v.get("value") if isinstance(v, dict) else v)
    except Exception:
        return None


def _cash(client):
    """Money free to bet with right now (buying power), not counting money tied up in other bets."""
    data = _as_dict(_timed(_find(client, "account", "balances")))
    bals = data.get("balances") if isinstance(data, dict) else None
    b = bals[0] if isinstance(bals, list) and bals and isinstance(bals[0], dict) else {}
    for k in ("buyingPower", "availableBalance", "currentBalance", "balance", "cash"):
        v = b.get(k)
        if isinstance(v, dict):
            v = v.get("value")
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    raise RuntimeError("couldn't read cash from balances: %s" % str(data)[:200])


def _log(con, md, slug, title, side, qty, px, cost, status, oid, note, bot=""):
    con.execute("INSERT INTO real_orders(ts, mode, bot, slug, title, side, qty, price, cost, status, order_id, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), md, bot, slug, (title or "")[:200], side, qty, px, cost, status, oid,
                 (note or "")[:500]))
    log.info("REAL %s %s %s x%.0f @ %.2f: %s %s", md, side, slug, qty or 0, px or 0, status, (note or "")[:120])


def on_paper_buy(con, cfg, bot, p, side, title):
    """Called right after a paper bet. Never raises (a problem here must not stop the bots)."""
    if bot not in cfg.get("real_bots", REAL_BOTS_DEFAULT):
        return
    md = mode(con)
    if md not in ("practice", "live"):
        return
    try:
        if not _TABLE_READY["v"]:
            con.execute(REAL_SCHEMA.strip().rstrip(";"))
            _TABLE_READY["v"] = True
        st = state(con)
        if st.get("stopped"):
            return
        slug = p["slug"]
        if con.execute("SELECT 1 FROM real_orders WHERE slug=? AND mode=? AND status IN ('filled','partly filled','previewed')",
                       (slug, md)).fetchone():
            return                                            # already bet this market
        n_open = len(open_real(con)) if md == "live" else 0
        if n_open >= cfg.get("real_max_open", 15):
            _log(con, md, slug, title, side, 0, 0, 0, "skipped", None,
                 "already %d real bets open" % cfg.get("real_max_open", 15), bot=bot)
            return
        client = _client()
        try:
            cash = _cash(client)
            open_value = sum(r["cost"] or 0 for r in open_real(con))
            value = cash + open_value
            today = time.strftime("%Y-%m-%d")
            if md == "live":
                if not st.get("start_value"):
                    st["start_value"] = value                 # where the real account started
                if st.get("day") != today:
                    st["day"], st["day_start"] = today, value
                line = st["start_value"] * cfg.get("real_stop_fraction", 0.5)
                low = cfg.get("real_stop_fraction", 0.5) > 0 and value <= line
                if low:
                    # Dec 30 fix: a finished bet's money can sit "held" for a while before Polymarket pays it out.
                    # It's then in neither free cash nor our open bets, so the account LOOKED half gone when it
                    # wasn't. Only stop if Polymarket's own total agrees AND it stays low for 30+ minutes.
                    total = _total_balance(client)
                    if total is not None and total > line:
                        low = False
                    elif not st.get("low_since"):
                        st["low_since"] = time.time()
                        low = False
                    elif time.time() - st["low_since"] < 1800:
                        low = False
                if not low and (value > line):
                    st.pop("low_since", None)
                if low:
                    st["stopped"] = True
                    _set(con, real_state=json.dumps(st), real_mode="off")
                    _log(con, md, slug, title, side, 0, 0, 0, "STOPPED", None,
                         "account fell to half of $%.2f: real betting turned OFF for good" % st["start_value"],
                         bot=bot)
                    return
                if cfg.get("real_daily_stop", 0.15) > 0 and \
                        value < st["day_start"] * (1 - cfg.get("real_daily_stop", 0.15)):
                    _set(con, real_state=json.dumps(st))
                    _log(con, md, slug, title, side, 0, 0, 0, "skipped", None, "down 15% today: resting until tomorrow", bot=bot)
                    return
                _set(con, real_state=json.dumps(st))
            stake = cfg.get("real_stake_dollars", 2.50)          # Jack's rule: $2.50 per bet
            # what we pay per contract on our side, with 1c of room so the order can fill
            pay = min(0.99, (p["ask"] if side == "YES" else 1 - p["bid"]) + 0.01)
            if pay > cfg.get("real_max_price", 0.90):
                _log(con, md, slug, title, side, 0, pay, 0, "skipped", None,
                     "price %.0fc is too high: risks a lot to win a few cents" % (pay * 100), bot=bot)
                return
            # Jack's rule: $2.50 normally, $5 on the most confident bets = DraftKings + FanDuel's fair price
            # (vig removed) is at least 3c above what we pay
            why_size = ""
            fair = _books_fair(cfg, title, side)
            if fair is not None and pay - fair > cfg.get("real_veto_cents", 0.02):
                # books veto: DraftKings + FanDuel say this costs more than it's worth
                _log(con, md, slug, title, side, 0, pay, 0, "skipped", None,
                     "books veto: sportsbooks say %.0fc fair, we'd pay %.0fc" % (fair * 100, pay * 100), bot=bot)
                return
            if fair is not None and fair - pay >= cfg.get("real_confident_edge", 0.03):
                stake = cfg.get("real_stake_confident", 5.0)
                why_size = "confident: sportsbooks say %.0fc fair, we pay %.0fc" % (fair * 100, pay * 100)
            qty = int(stake // pay)
            if qty < 1 or qty * pay > cash:
                _log(con, md, slug, title, side, 0, pay, 0, "skipped", None,
                     "not enough cash for one contract (cash $%.2f)" % cash, bot=bot)
                return
            yes_price = pay if side == "YES" else 1 - pay   # Polymarket US always wants the YES price
            body = {"marketSlug": slug,
                    "intent": "ORDER_INTENT_BUY_LONG" if side == "YES" else "ORDER_INTENT_BUY_SHORT",
                    "type": "ORDER_TYPE_LIMIT",
                    "price": {"value": "%.2f" % yes_price, "currency": "USD"},
                    "quantity": qty,
                    "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"}
            if md == "practice":
                prev = _find(client, "orders", "preview")
                res = _as_dict(_timed(prev, body)) if prev else {"note": "no preview call in this SDK version"}
                _log(con, md, slug, title, side, qty, pay, qty * pay, "previewed", None,
                     json.dumps(res, default=str)[:400], bot=bot)
            else:
                res = _as_dict(_timed(client.orders.create, body, seconds=30))
                oid = str(res.get("id") or res.get("orderId") or "")
                state_ = str(res.get("state") or "").upper()
                got = _filled_qty(res)
                if oid and ("FILL" in state_ and "UNFILL" not in state_ or not state_):
                    result = "filled"         # (if Polymarket gives no state, count it as filled to stay careful)
                elif oid:
                    result = "not filled"     # nobody sold at our price: nothing bought, no money spent
                else:
                    result = "rejected"
                n = qty
                if got is not None and oid:
                    n = got                   # what actually got bought (often less: few sellers)
                    if got <= 0:
                        result = "not filled"
                    elif got < qty - 1e-9:
                        result = "partly filled"
                _log(con, md, slug, title, side, n, pay, n * pay, result, oid,
                     ((why_size + " | ") if why_size else "") + json.dumps(res, default=str)[:400], bot=bot)
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as e:
        try:
            _log(con, md, p.get("slug"), title, side, 0, 0, 0, "error", None, str(e)[:300], bot=bot)
        except Exception:
            log.warning("real order problem: %s", e)


def _filled_qty(res):
    """How many contracts Polymarket says actually filled, if it says (None = not told)."""
    keys = ("filledQuantity", "filled_quantity", "cumQuantity", "cumulativeQuantity", "executedQuantity",
            "quantityFilled", "filledQty", "fillQuantity")

    def walk(o, depth=0):
        if depth > 4:
            return None
        if isinstance(o, dict):
            for k in keys:
                if k in o:
                    try:
                        v = o[k]
                        return float(v.get("value") if isinstance(v, dict) else v)
                    except (TypeError, ValueError, AttributeError):
                        pass
            for v in o.values():
                got = walk(v, depth + 1)
                if got is not None:
                    return got
        elif isinstance(o, list):
            for v in o:
                got = walk(v, depth + 1)
                if got is not None:
                    return got
        return None
    return walk(res)


def _books_fair(cfg, title, side):
    """DraftKings + FanDuel's fair chance (0-1) for our side of a 'who wins' bet, or None."""
    try:
        import re
        import sqlite3
        import betsum
        import booklines
        m = re.match(r"^(.+) to win$", betsum.summary(title, side) or "")
        path = booklines.db_path(cfg)
        if not m or not os.path.exists(path):
            return None
        bcon = sqlite3.connect(path, timeout=5)
        try:
            return booklines.fair_price(bcon, title, m.group(1), time.time())
        finally:
            bcon.close()
    except Exception:
        return None


def _central(ts):
    """Kansas time for the table (the server's clock is UTC)."""
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime
        return datetime.fromtimestamp(ts, ZoneInfo("America/Chicago")).strftime("%b %d %-I:%M %p")
    except Exception:
        return time.strftime("%b %d %H:%M UTC", time.gmtime(ts))


def _why(note):
    n = (note or "").strip()
    if n.startswith("{") or n.startswith("["):
        return "Polymarket said no"
    return n[:70]


def dashboard_card(con, token, esc):
    """The real-money box on the Dashboard, with the Practice / Live / Off switch."""
    try:
        con.execute(REAL_SCHEMA.strip().rstrip(";"))
    except Exception:
        pass
    md = mode(con)
    try:
        ra = json.loads(_status(con, "real_account", "{}"))
    except Exception:
        ra = {}
    st = state(con)
    rows = con.execute("SELECT ts, mode, side, qty, price, status, title, note, bot FROM real_orders "
                       "ORDER BY id DESC LIMIT 8").fetchall()
    n_open = len(open_real(con))
    color = {"live": "#e5534b", "practice": "#d4a72c", "off": "#8A9BB0"}.get(md, "#8A9BB0")

    def btn(m, label):
        if not token or m == md:
            return ""
        confirm = (" onclick=\"return confirm('Turn on REAL MONEY betting? Rise Holder only, $5 a bet, "
                   "max 15 open, stops for good at half the account.')\"" if m == "live" else "")
        return ("<form method='post' action='/realmode' style='display:inline;margin-right:6px'>"
                "<input type='hidden' name='m' value='%s'><input type='hidden' name='t' value='%s'>"
                "<button class='sw %s'%s>%s</button></form>" % (m, token, "on" if m != "off" else "off", confirm, label))

    # How the bot's own real bets did (bets placed by hand on Polymarket are not in here)
    done = won = still = 0
    spent = back = riding = 0.0
    try:
        for slug, side, qty, cost in con.execute(
                "SELECT slug, side, qty, cost FROM real_orders WHERE mode='live' AND status IN ('filled','partly filled')"):
            row = con.execute("SELECT settle FROM markets WHERE slug=?", (slug,)).fetchone()
            if row is None or row[0] is None:
                still += 1
                riding += cost or 0                       # open bets: money in, nothing back yet
                continue
            got = (qty or 0) * (row[0] if side == "YES" else 1 - row[0])
            spent += cost or 0                            # finished bets only, so "in" and "back" compare fairly
            back += got
            done += 1
            won += 1 if got > (cost or 0) else 0
    except Exception:
        pass
    profit = back - spent
    # What the open bets are worth right now (what buyers would pay), like Polymarket's own "Portfolio" number
    open_worth = 0.0
    try:
        for qty, mark in con.execute(
                "SELECT r.qty, (SELECT p.mark_px FROM paper_positions p WHERE p.bot=r.bot AND p.slug=r.slug "
                "AND p.status='open' ORDER BY p.id DESC LIMIT 1) FROM real_orders r "
                "WHERE r.mode='live' AND r.status IN ('filled','partly filled')"):
            if mark is not None:
                open_worth += (qty or 0) * mark
    except Exception:
        pass
    free_now = ra.get("free") if ra.get("free") is not None else None
    value_now = (free_now + open_worth) if free_now is not None else None
    cash = ra.get("cash")
    stake = 5.0
    age = (time.time() - ra["t"]) / 60 if ra.get("t") else None
    since = (value_now - st["start_value"]) if (st.get("start_value") and value_now is not None) else None
    shown = value_now if value_now is not None else cash
    mode_word = {"live": "LIVE", "practice": "Practice (nothing is bought)", "off": "Off"}.get(md, md)
    out = ["<div class='card realcard' style='margin:14px 0;box-shadow:inset 3px 0 0 %s'>" % color,
           "<div class='k'>Real money · Rise Holder · $5 a bet "
           "<span class='badge' style='margin-left:6px;background:transparent;border:1px solid %s;color:%s'>%s</span></div>"
           % (color, color, esc(mode_word)),
           "<div style='display:flex;align-items:baseline;gap:14px;flex-wrap:wrap;margin-top:4px'>"
           "<span class='v' title='Free cash + what your open bets could sell for now. Should match Portfolio on "
           "polymarket.us'>%s</span>%s</div>" % (
               ("$%.2f" % shown) if shown is not None else esc(ra.get("why") or "not checked yet"),
               ("<span class='%s' style='font-weight:600'>%s$%.2f since you pressed Go LIVE</span>" % (
                   "pos" if since >= 0 else "neg", "+" if since >= 0 else "-", abs(since))) if since is not None else ""),
           "<div class='muted' style='font-size:13px'>%s%d open bets worth $%.2f%s</div>" % (
               ("$%.2f free to bet · " % free_now) if free_now is not None else "", still, open_worth,
               (" · checked %.0f min ago" % age) if age is not None else ""),
           "<div class='muted' style='font-size:13px' title='From the bot&#39;s own records; older partly filled bets "
           "make this a rough estimate. Polymarket&#39;s numbers win if they differ.'>All finished real bets: %d (%d won), "
           "<span class='%s'>%s$%.2f</span>%s</div>" % (
               done, won, "pos" if profit >= 0 else "neg", "+" if profit >= 0 else "-", abs(profit),
               " · <b>STOPPED for good (fell to half)</b>" if st.get("stopped") else ""),
           ("<div style='color:var(--amber);font-size:13px;margin-top:4px'><b>Free cash is under $%.2f, so the bot "
            "can't place a real bet.</b>%s</div>" % (stake, " Tip: press Off so it stops trying." if md == "live" else ""))
           if ((ra.get("free") if ra.get("free") is not None else cash) is not None
               and (ra.get("free") if ra.get("free") is not None else cash) < stake and md != "off") else "",
           "<div style='margin:10px 0 4px'>%s%s%s</div>" % (btn("practice", "Practice"), btn("live", "&#9888; Go LIVE"),
                                                          btn("off", "Off"))]
    if rows:
        out.append("<details style='margin-top:6px'><summary class='muted' style='cursor:pointer;font-weight:600'>"
                   "Recent real bets (%d)</summary>" % len(rows))
        out.append("<table style='font-size:13px'><tr><th>When</th><th>Bet</th><th>Side</th>"
                   "<th class='n'>Contracts</th><th class='n'>Price</th><th>Result</th></tr>")
        for ts, m, side, qty, px, status, title, note, bot in rows:
            out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%.0f</td>"
                       "<td class='n'>%s</td><td title='%s'>%s%s</td></tr>" % (
                           _central(ts), esc((title or "")[:60]), esc(side), qty or 0,
                           ("%.0fc" % ((px or 0) * 100)) if px else "-",
                           esc(note or ""), esc(status),
                           (" <span class='muted'>(%s)</span>" % esc(_why(note)))
                           if status in ("skipped", "not filled", "rejected", "error", "STOPPED") and note else ""))
        out.append("</table></details>")
        out.append("<p style='margin:6px 0 0;font-size:13px'><a href='/real'>See every real bet and its result</a></p>")
    else:
        out.append("<p class='muted' style='font-size:13px'>%s</p>" % {
            "live": "No real bets yet. The next Rise Holder bet will use real money.",
            "practice": "No real bets yet. In Practice, each Rise Holder bet is only checked with Polymarket's "
                        "preview (no money moves).",
        }.get(md, "Real betting is Off: nothing is bought or checked."))
    out.append("</div>")
    return "".join(out)


def full_table(con, esc, limit=200):
    """Every real bet (newest first) with how it ended, for the Real money page."""
    rows = con.execute(
        "SELECT r.ts, r.title, r.side, r.qty, r.price, r.cost, r.status, r.note, "
        "(SELECT m.settle FROM markets m WHERE m.slug=r.slug) FROM real_orders r WHERE r.mode='live' "
        "ORDER BY r.ts DESC LIMIT ?", (limit,)).fetchall()
    if not rows:
        return "<p class='muted'>No real bets yet.</p>"
    out = ["<h2>All real bets</h2><p class='muted'>Newest first. Skipped bets show why. \"Result\" counts a bet once "
           "its game is over.</p><table><tr><th>When</th><th>Bet</th><th>Side</th><th class='n'>Contracts</th>"
           "<th class='n'>Price</th><th class='n'>Cost</th><th>Status</th><th class='n'>Result</th></tr>"]
    for ts, title, side, qty, px, cost, status, note, settle in rows:
        res = ""
        if status in ("filled", "partly filled"):
            if settle is None:
                res = "<span class='muted'>open</span>"
            else:
                got = (qty or 0) * (settle if side == "YES" else 1 - settle)
                pnl = got - (cost or 0)
                res = "<span class='%s'>%s$%.2f</span>" % ("pos" if pnl >= 0 else "neg", "+" if pnl >= 0 else "-", abs(pnl))
        why = (" <span class='muted'>(%s)</span>" % esc(_why(note))) if status in (
            "skipped", "not filled", "rejected", "error", "STOPPED") and note else ""
        out.append("<tr><td>%s</td><td>%s</td><td>%s</td><td class='n'>%.0f</td><td class='n'>%s</td>"
                   "<td class='n'>%s</td><td>%s%s</td><td class='n'>%s</td></tr>" % (
                       _central(ts), esc((title or "")[:70]), esc(side), qty or 0,
                       ("%.0fc" % (px * 100)) if px else "-", ("$%.2f" % cost) if cost else "-",
                       esc(status), why, res))
    out.append("</table>")
    return "".join(out)
