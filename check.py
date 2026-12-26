"""
Self-check page for Poly Desk (/check).

Runs a handful of health checks and returns plain text with [OK] / [WARN] /
[PROBLEM] on each line, plus the robot's most recent warnings and errors.
Made to be copied and pasted to Claude.
"""

import json
import logging
import time
from collections import deque
from datetime import datetime, timezone

RECENT_PROBLEMS = deque(maxlen=30)  # last warnings/errors since the robot started


class ProblemCatcher(logging.Handler):
    """Remembers recent warnings and errors so /check can show them."""

    def emit(self, record):
        if record.levelno >= logging.WARNING:
            try:
                RECENT_PROBLEMS.append("%s %s %s" % (
                    datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%m-%d %H:%M UTC"),
                    record.levelname, record.getMessage()[:300]))
            except Exception:
                pass


def install():
    logging.getLogger().addHandler(ProblemCatcher())


def _iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def self_check(cfg, db_connect):
    con = db_connect(cfg["db_path"])
    lines = []

    def add(level, name, detail):
        tag = {"ok": "[OK]     ", "warn": "[WARN]   ", "bad": "[PROBLEM]"}[level]
        lines.append("%s %s: %s" % (tag, name, detail))

    now = time.time()
    try:
        st = {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM status")}

        # 1. Is it scanning?
        last = float(st["last_cycle"]) if st.get("last_cycle") else 0
        prog = float(st["scan_progress_ts"]) if st.get("scan_progress_ts") else 0
        newest = max(last, prog)
        if not newest:
            add("bad", "Scanning", "no scan has ever finished")
        else:
            age = (now - newest) / 60
            add("bad" if age > 15 else "ok", "Scanning",
                "last activity %.1f min ago, %s markets, last full scan took %ss" % (
                    age, st.get("markets_tracked", "?"), st.get("cycle_seconds", "?")))

        # 2. Are the websites answering?
        req = float(st.get("api_requests") or 0)
        err = float(st.get("api_errors") or 0)
        rate = 100 * err / req if req else 0
        add("ok" if rate < 2 else ("warn" if rate < 10 else "bad"), "Polymarket US errors",
            "%.0f errors out of %.0f requests (%.1f%%)" % (err, req, rate))
        if st.get("last_error"):
            add("warn", "Last scan error", st["last_error"][:200])
        cross = json.loads(st["cross"]) if st.get("cross") else None
        if not cross:
            add("warn", "Other exchanges", "not read yet")
        else:
            for name in ("Kalshi", "Polymarket"):
                if name in cross.get("errors", {}):
                    add("warn", name, "error: " + cross["errors"][name][:150])
                elif name in cross.get("counts", {}):
                    c = cross["counts"][name]
                    add("ok", name, "%s markets read, %s matched" % (c["markets"], c["matched"]))

        # 3. Does each piggy bank's math add up?
        bad_math, below = [], []
        for r in con.execute("SELECT k, v FROM paper_wallet WHERE k LIKE 'start:%'").fetchall():
            bot, start = r["k"][6:], r["v"]
            cash_row = con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone()
            cash = cash_row[0] if cash_row else 0
            spent = con.execute("SELECT COALESCE(SUM(cost),0) FROM paper_positions WHERE bot=?",
                                (bot,)).fetchone()[0]
            back = con.execute("SELECT COALESCE(SUM(cost+pnl),0) FROM paper_positions "
                               "WHERE bot=? AND status='closed'", (bot,)).fetchone()[0]
            expected = start - spent + back
            if abs(expected - cash) > 0.05:
                bad_math.append("%s (cash %.2f, expected %.2f)" % (bot, cash, expected))
            elif cash < -0.01:
                below.append("%s is at $%.2f after late results came in" % (bot, cash))
        add("bad" if bad_math else "ok", "Wallet math",
            "; ".join(bad_math) if bad_math else "every bot's cash adds up" + (
                " (%s)" % "; ".join(below) if below else ""))

        # 4. Are any bets stuck?
        # Past their sell time AND their market is still open (bets in closed markets
        # are just waiting for the result, which is normal)
        stuck = con.execute("SELECT COUNT(*) FROM paper_positions p LEFT JOIN markets m ON m.slug=p.slug "
                            "WHERE p.status='open' AND p.exit_after IS NOT NULL AND p.exit_after < ? "
                            "AND COALESCE(m.open, 1)=1", (now - 15 * 60,)).fetchone()[0]
        add("warn" if stuck else "ok", "Stuck bets",
            ("%d bets are 15+ min past their sell time" % stuck) if stuck else "none past their sell time")
        waiting = con.execute("SELECT COUNT(*) FROM paper_positions p JOIN markets m ON m.slug=p.slug "
                              "WHERE p.status='open' AND m.open=0").fetchone()[0]
        if waiting:
            wrows = con.execute("SELECT p.slug, MIN(COALESCE(m.last_seen, p.opened_ts)) FROM paper_positions p "
                               "JOIN markets m ON m.slug=p.slug WHERE p.status='open' AND m.open=0 "
                               "GROUP BY p.slug").fetchall()
            oldest_h = max((now - (r[1] or now)) / 3600 for r in wrows) if wrows else 0
            try:
                seen = json.loads(con.execute("SELECT v FROM status WHERE k='settle_seen'").fetchone()[0])
            except Exception:
                seen = {}
            counts, fresh = {}, 0
            for r in wrows:
                seen_one = seen.get(r[0])
                if seen_one and now - seen_one[1] < 3600:
                    fresh += 1
                key = (seen_one[0] if seen_one else "not checked yet").replace("MARKET_STATUS_", "").lower()
                counts[key] = counts.get(key, 0) + 1
            add("warn" if oldest_h > 24 else "ok", "Waiting on results",
                "%d bets in closed markets, oldest closed %.0f h ago; %d of %d markets checked in the last hour "
                "(quick bets sell after 4 h, hold-to-result bets wait up to 2 days)" % (
                    waiting, oldest_h, fresh, len(wrows)))
            lines.append("          Polymarket says: " + ", ".join("%s %d" % kv for kv in sorted(counts.items())))
            try:
                odd = json.loads(con.execute("SELECT v FROM status WHERE k='settle_unknown'").fetchone()[0])
                for slug, raw in list(odd.items())[:3]:
                    lines.append("          resolved but odd result: %s -> %s" % (slug[:60], raw[:200]))
            except Exception:
                pass
        nomark = con.execute("SELECT COUNT(*) FROM paper_positions WHERE status='open' "
                             "AND mark_px IS NULL").fetchone()[0]
        if nomark:
            add("warn", "Bets with no value", "%d open bets have no 'worth now'" % nomark)

        # 5. Is the order book being read?
        sk = json.loads(st["paper_skipped"]) if st.get("paper_skipped") else {}
        bought = con.execute("SELECT COUNT(*) FROM paper_positions WHERE opened_ts > ?",
                             (now - 86400,)).fetchone()[0]
        nob = sk.get("no order book", 0)
        if nob and nob > bought:
            add("bad", "Order book", "couldn't read it %d times (bought %d in the last day)" % (nob, bought))
        else:
            add("ok", "Order book", "readable (%d failures); bets in last day: %d; skips: %s" % (
                nob, bought, ", ".join("%s %d" % kv for kv in sk.items()) or "none"))

        # 6. Are final results being read?
        settled = con.execute("SELECT COUNT(*) FROM markets WHERE settle IS NOT NULL").fetchone()[0]
        paid = con.execute("SELECT COUNT(*) FROM paper_positions WHERE exit_why LIKE 'market ended%'").fetchone()[0]
        noresult = con.execute("SELECT COUNT(*) FROM paper_positions WHERE exit_why LIKE 'market closed, no result%' "
                               "AND closed_ts > ?", (now - 86400,)).fetchone()[0]
        add("ok" if (settled or not noresult) else "warn", "Final results",
            "%d markets with a result read; %d bets paid out by result; %d closed without a result (last day)" % (
                settled, paid, noresult))

        # 5b. Fees: the numbers Polymarket sends per market (fee = number x contracts x price x (1 - price))
        row = con.execute("SELECT v FROM status WHERE k='fee_seen'").fetchone()
        if row and row[0]:
            seen = json.loads(row[0])
            top = sorted(seen.items(), key=lambda kv: -kv[1])[:4]
            add("ok", "Fees", "fee numbers Polymarket sends: %s (fee = number x contracts x price x (1-price); "
                "nothing taken from winnings at the end)" % ", ".join("%s on %d markets" % kv for kv in top))

        # 6a. Bet sanity: bets that look "valid" to a machine but are clearly not what a bot should buy
        import re as _re
        weird = []
        rows = con.execute(
            "SELECT p.bot, p.title, p.entry_px, p.mark_px, p.opened_ts, m.end_date, p.status FROM paper_positions p "
            "LEFT JOIN markets m ON m.slug=p.slug WHERE p.opened_ts > ? AND (p.exit_why IS NULL OR "
            "p.exit_why NOT LIKE 'cancelled%')", (now - 86400,)).fetchall()
        esports = _re.compile(r"ebasketball|efootball|ehockey|esoccer|ebattles|esports|nba ?2k|madden|"
                              r"\b(?:game|map) \d+ winner\b|counter.?strike|\bcs2\b|valorant|league of legends|"
                              r"\bdota\b|overwatch|rocket league|natus vincere|"
                              r"\(\w{3,}\) vs\.? [^()\-]+\(\w{3,}\)", _re.I)
        game_bots = ("Sharp Picker", "Sharp Picker Lite", "Steam Chaser", "ESPN Odds Picker", "Revenge Bot",
                     "Rise Holder", "Dip Holder", "CFB Dog Bot", "CBB Home Value Bot", "Injury News Bot",
                     "Fade the Public Bot")
        for bot, title, px, mark, ots, end_date, status in rows:
            why = None
            if esports.search(title or ""):
                why = "video-game / e-sports market"
            elif bot in game_bots and end_date and not _re.search(r"\bvs\.?\b|\bv\b|against|\bat\b", title or "", _re.I):
                try:
                    from datetime import datetime as _dt
                    end = _dt.fromisoformat(str(end_date).replace("Z", "+00:00")).timestamp()
                    if end - ots > 8 * 86400:
                        why = "season-long market for a game bot"
                except ValueError:
                    pass
            # a fake price shows right away; later drops are just the game going badly (or already lost)
            if (not why and status == 'open' and px and mark is not None and px - mark > 0.15
                    and now - ots < 30 * 60):
                why = "bought %.0fc, real buyers pay %.0fc (fake price?)" % (px * 100, mark * 100)
            if why:
                weird.append("%s: %s (%s)" % (bot, (title or "")[:60], why))
        add("warn" if weird else "ok", "Bet sanity",
            ("%d bet(s) in the last day look wrong" % len(weird)) if weird else
            "no odd bets in the last day (no e-sports, no season-long bets for game bots, no fake prices)")
        for w in weird[:6]:
            lines.append("          odd bet: " + w)

        # 6b. Sportsbook Picker
        row = con.execute("SELECT v FROM status WHERE k='sharp'").fetchone()
        sh = json.loads(row[0]) if row and row[0] else None
        if not sh or not sh.get("has_key"):
            add("warn", "Sportsbook Picker", "no odds key yet (odds_api_key.txt)")
        elif sh.get("error"):
            add("warn", "Sportsbook Picker", sh["error"])
        else:
            add("ok", "Sportsbook Picker", "%d games read, %d Polymarket markets matched, %s free credits left" % (
                sh.get("games", 0), sh.get("matched", 0),
                "?" if sh.get("credits_left") is None else "%.0f" % sh["credits_left"]))
            for nm in sh.get("near_misses") or []:
                lines.append("          near miss: " + nm)

        # 6c. Revenge Bot
        row = con.execute("SELECT v FROM status WHERE k='revenge'").fetchone()
        rv = json.loads(row[0]) if row and row[0] else None
        if rv:
            if rv.get("error"):
                add("warn", "Revenge Bot", rv["error"])
            else:
                add("ok", "Revenge Bot", "%d past games loaded (%d days read), %d revenge rematches coming up, "
                    "%d Polymarket markets matched" % (rv.get("games", 0), rv.get("days", 0), rv.get("rematches", 0),
                                                       rv.get("matched", 0)))
                add("ok", "ESPN Odds Picker", "%d upcoming games with fresh ESPN odds, %d Polymarket markets matched" % (
                    rv.get("odds_games", 0), rv.get("odds_matched", 0)))
        try:
            pk = json.loads(con.execute("SELECT v FROM status WHERE k='picks'").fetchone()[0])
            bets = dict(con.execute("SELECT bot, COUNT(*) FROM paper_positions WHERE opened_ts > ? GROUP BY bot",
                                    (now - 86400,)).fetchall())
            add("ok", "New ESPN bots", "; ".join(
                "%s: %d spots now, %d on Polymarket, %d bets last day" % (b, v["spots"], v["matched"], bets.get(b, 0))
                for b, v in pk.items()))
        except Exception:
            add("warn", "New ESPN bots", "no report yet (wait one scan after a restart)")
        try:
            import sqlite3 as _sq
            sp = cfg["db_path"].replace("lab.db", "shadow.db") if cfg["db_path"].endswith("lab.db") \
                else cfg["db_path"] + ".shadow"
            scon = _sq.connect(sp, timeout=10)
            o, f, day = scon.execute(
                "SELECT SUM(status='open'), SUM(status='closed'), SUM(opened_ts > ?) FROM paper_positions",
                (time.time() - 86400,)).fetchone()
            lv = scon.execute("SELECT COUNT(*) FROM paper_positions WHERE bot LIKE 'Lab: LIVE%'").fetchone()[0]
            scon.close()
            add("ok" if (o or f) else "warn", "Hidden test bots",
                "%d bets open, %d finished, %d placed in the last day (%d by the in-game LIVE ones)" % (
                    o or 0, f or 0, day or 0, lv or 0))
        except Exception as e:
            add("warn", "Hidden test bots", "couldn't read them: %s" % str(e)[:100])
        try:
            import booklines
            bs = booklines.status()
            if bs.get("ok"):
                add("ok", "SharpAPI (free sportsbook lines)", "last sweep %.0f min ago: %d game lines saved, %d calls so far, "
                    "%d leagues: %s" % ((time.time() - bs["last"]) / 60, bs["rows"], bs["calls"], len(bs["leagues"]),
                                         ", ".join(bs["leagues"][:40]) or "-"))
            else:
                extra = ""
                if bs.get("sweep_started"):
                    extra = " (page %s, running %.0f min, %d calls so far)" % (
                        bs.get("page", "?"), (time.time() - bs["sweep_started"]) / 60, bs.get("calls", 0))
                add("warn", "SharpAPI (free sportsbook lines)", (bs.get("error") or "not running") + extra)
        except Exception:
            pass
        try:
            tv = json.loads(con.execute("SELECT v FROM status WHERE k='torvik'").fetchone()[0])
            if tv.get("teams"):
                add("ok", "T-Rank (free CBB ratings)", "%d teams, season %s, read %.1f h ago" % (
                    tv["teams"], tv.get("season"), tv.get("age_h") or 0))
            else:
                add("warn", "T-Rank (free CBB ratings)", "not read: %s (CBB bot uses the homemade rating)" % (
                    tv.get("error") or "not tried yet"))
        except Exception:
            pass

        try:
            mb = con.execute("SELECT v FROM status WHERE k='memory_mb'").fetchone()
            lr = con.execute("SELECT v FROM status WHERE k='last_memory_restart'").fetchone()
            ago = (now - float(lr[0])) / 3600 if lr and lr[0] else None
            add("warn" if ago is not None and ago < 24 else "ok", "Memory",
                "robot using %s MB%s" % (mb[0] if mb else "?",
                                         "; restarted itself %.1f h ago for using too much" % ago if ago is not None and ago < 24 else ""))
        except Exception:
            pass

        try:
            ra = json.loads(con.execute("SELECT v FROM status WHERE k='real_account'").fetchone()[0])
            if ra.get("connected"):
                add("ok", "Real Polymarket account", "connected, %s; %s; raw: %s" % (
                    "cash $%.2f" % ra["cash"] if ra.get("cash") is not None else "cash not found yet",
                    ra.get("why", ""), json.dumps(ra.get("balances"))[:300]))
            else:
                add("warn", "Real Polymarket account", "not connected: %s" % ra.get("why", "?"))
        except Exception:
            add("warn", "Real Polymarket account", "no check yet (wait one scan)")

        # 7. Phone alerts
        add("ok" if cfg.get("ntfy_topic") else "warn", "Phone alerts",
            "on" if cfg.get("ntfy_topic") else "not set up")
    except Exception as e:
        add("bad", "Self-check itself", "crashed: %s" % e)
    finally:
        con.close()

    out = ["Poly Desk self-check  (%s)" % _iso(now), "Copy ALL of this text and paste it to Claude.", ""]
    out += lines
    out += ["", "Recent warnings/errors in the robot's diary (since its last restart, newest last):"]
    out += list(RECENT_PROBLEMS) or ["  none"]
    return "\n".join(out)
