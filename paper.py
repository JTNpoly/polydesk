"""
Pretend wallet + bots for Poly Desk.

Every bot trades FAKE money from one shared wallet (starts at $1,500) at REAL
Polymarket US prices: it buys at the ask, sells at the bid, and pays taker fees.
Nothing here ever touches a real account.

Each bot has a "job card": a simple rule saying when to buy and when to sell.
"""

import logging
import json
import math
import sqlite3
import random
import re
import time
from datetime import datetime

log = logging.getLogger("polydesk")

PAPER_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_wallet (k TEXT PRIMARY KEY, v REAL);
CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot TEXT, slug TEXT, title TEXT, url TEXT, side TEXT,
    game TEXT,
    qty INTEGER, entry_px REAL, entry_fee REAL, cost REAL,
    opened_ts REAL, exit_after REAL, why TEXT,
    status TEXT DEFAULT 'open',
    mark_px REAL, closed_ts REAL, exit_px REAL, exit_fee REAL, pnl REAL, exit_why TEXT
);
CREATE INDEX IF NOT EXISTS pp_status ON paper_positions(status);
CREATE INDEX IF NOT EXISTS pp_bot ON paper_positions(bot, status);
CREATE INDEX IF NOT EXISTS pp_slug ON paper_positions(slug);
CREATE INDEX IF NOT EXISTS pp_closed ON paper_positions(closed_ts);
CREATE TABLE IF NOT EXISTS paper_equity (ts REAL PRIMARY KEY, equity REAL, cash REAL);
CREATE TABLE IF NOT EXISTS paper_bot_equity (ts REAL, bot TEXT, equity REAL, start REAL, PRIMARY KEY (ts, bot));
CREATE INDEX IF NOT EXISTS pbe_bot ON paper_bot_equity(bot, ts);
CREATE TABLE IF NOT EXISTS paper_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot TEXT, slug TEXT, title TEXT, url TEXT, game TEXT, side TEXT,
    px REAL, qty REAL, sell_px REAL, placed_ts REAL
);
"""

BOTS = {
    "Momentum": "A price jumped 10c+ (and at least 3x the toll), toll is 1c, not a live game: "
                "bet it keeps going. Sells after 1 hour.",
    "Snapback": "Same jump: bet it bounces back. Sells after 1 hour.",
    "Copycat": "Kalshi or main Polymarket prices it 5c+ differently (more than the toll), toll is 1c: "
               "bet Polymarket US catches up. Sells when the gap closes or after 1 day.",
    "Favorites": "Priced 80-95c, toll is 1c, busy market (100+ traded), ends in 6 hours to 5 days; sports only "
                 "2+ hours before a known start time; no live games, crypto, table tennis "
                 "or esports: buy the likely winner. Holds until the result (waits up to 2 days for it).",
    "Favorites (old rules)": "Favorites before the Dec 1 fix, kept for the record: it bought unlabeled "
                             "table-tennis totals and matches about to start. Paused for good.",
    "Dip Flipper": "Sports, not live, busy market, real toll 2c or less: price DROPPED 5c+ -> buy, betting it "
                   "bounces back. Sells when the price is up 6c (win) or down 6c (loss), or after 2 hours.",
    "Rise Flipper": "Same markets: price ROSE 5c+ -> buy, betting it keeps rising. "
                    "Sells when the price is up 6c (win) or down 6c (loss), or after 2 hours.",
    "Momentum Live": "Like Momentum, but ONLY live games (sets, quarters, matches ending within 12 hours): "
                     "bet the jump keeps going. Sells after 10 minutes.",
    "Snapback Live": "Like Snapback, but ONLY live games: bet the jump bounces back. Sells after 10 minutes.",
    "LIVE Rise Soccer": "Promoted from the Bot report card: during a soccer game, a price jumps 5c+ (usually a goal): "
                        "bet the team that's rising. Holds to the result.",
    "LIVE Fade NBA": "Promoted from the Bot report card: during an NBA game, a price swings 5c+: bet it went too far "
                     "(buy the other side). Holds to the result.",
    "Longshot Fader": "Sports, busy market, not live, ends in 12 hours to 7 days: when an underdog is priced "
                      "2-10c, bet AGAINST it (buy NO at 90-98c). People overpay for long shots. "
                      "Holds until the result (waits up to 2 days for it).",
    "Sharp Picker": "NFL and NBA games: reads sharp sportsbooks (Pinnacle first) and works out each team's "
                    "fair chance. If Polymarket sells a team 4c+ cheaper than that (after the fee), buy it. "
                    "Holds until the result.",
    "Sharp Picker Lite": "Same as Sharp Picker, but bets on smaller edges (2c+ after the fee): more bets, "
                         "so we learn faster whether the sportsbook idea works. Holds until the result.",
    "Bundle Bot": "Events where exactly one outcome wins (prices add up to about $1), ending within 21 days: "
                  "if buying ONE OF EACH outcome costs under 97c (after fees, from the real order book), buy "
                  "them all. One of them must win and pays $1. Holds until the result.",
    "Whale Follower": "Watches ~40 busy sports games. When a big burst of trading (500+ contracts between "
                      "scans) pushes the price 2c+ one way, follow the big money. Holds until the result.",
    "Consistency Checker": "Any category. Finds 'ladders' of the same question at different numbers (more than "
                           "220 vs more than 225 points, BTC above 90k vs above 95k). The higher number can never "
                           "be MORE likely. When prices say it is, buy YES on the lower + NO on the higher: at "
                           "least one always pays $1. Only if both cost under 97c together (real order book, "
                           "after fees). Holds until the result.",
    "Steam Chaser": "NFL and NBA: when the sharp sportsbooks MOVE a team's chance by 3+ points between checks "
                    "(news, injuries) and Polymarket still sells that team cheaper than the new chance (1c+ "
                    "after the fee), jump in before Polymarket catches up. Holds until the result.",
    "Deadline Decay": "Not sports. 'Will X happen by [date]?' markets priced 3-15c, ending in 1-14 days: drama "
                      "usually doesn't happen, so bet NO (85-97c). Skips crypto prices and coin flips. "
                      "Holds until the result.",
    "Revenge Bot": "NBA, NHL, NFL and college rematches this season: if a team LOST BIG last time (8+ points, or "
                   "2+ goals in the NHL), bet on it to win the rematch when it's priced 15-85c, the market is busy and the "
                   "game is 2+ hours away. Fans overrate the last result. Holds until the result.",
    "Rise Holder": "Same trigger as Rise Flipper (sports, not live, price ROSE 5c+), but never sells: holds until "
                   "the result (fee paid once). Only markets that finish within 5 days; no season-long futures, "
                   "coin flips or esports.",
    "Dip Holder": "Same trigger as Dip Flipper (sports, not live, price DROPPED 5c+, buys the cheaper side), but "
                  "never sells: holds until the result (fee paid once). Only markets that finish within 5 days; "
                  "no season-long futures, coin flips or esports.",
    "ESPN Odds Picker": "NBA, NHL, NFL and college games: takes ESPN's free sportsbook odds (DraftKings), removes the "
                        "bookmaker's cut to get each team's fair chance, and buys when Polymarket sells a team 2c+ "
                        "cheaper (after the fee). Holds until the result.",
    "CFB Dog Bot": "Jack's hunch: college football underdogs at +300 or shorter whose offense is top 25 and defense "
                   "top 50 (points per game, this season). Backs the dog on Polymarket at 20-55c. Holds to the result.",
    "CBB Home Value Bot": "College basketball: the home team is rated better (homemade KenPom-style margin rating, home "
                          "court taken out) but the sportsbooks make it an underdog or coin flip. Backs the home team. "
                          "Holds to the result.",
    "Injury News Bot": "When ESPN's sportsbook line moves a team 5+ points within 8 hours of the game (usually injury or "
                       "lineup news), backs that team on Polymarket if its price is still 3c+ behind. Holds to the result.",
    "Fade the Public Bot": "Within 8 hours of a game, if Polymarket prices the favorite 5c+ above the sportsbooks' fair "
                           "chance (the crowd piled on), backs the other side. Holds to the result.",
    "Store Bot": "Acts like the store, not the shopper. Sports, busy-ish market (100+ traded), not live, gap between buyers and "
                 "sellers 3c+: offers to buy 1c above the best buyer and waits. If a seller takes it, it offers "
                 "to sell 2c higher. No fee on waiting offers. Gives up on an offer after 30 min; sells at a "
                 "loss if the price drops 4c or after 2 hours. (Practice fills are a guess: rougher score.)",
}


FLIPPERS = ("Dip Flipper", "Rise Flipper")
# When a bot's rules were last changed in a big way: the luck meter only counts
# bets made after this, so old broken rules don't count against (or for) it.
RULES_CHANGED = {
    "Dip Flipper": "2026-11-30T21:15:00+00:00",   # fair 6c win / 6c loss lines
    "Rise Flipper": "2026-11-30T21:15:00+00:00",
}

HOLD_TO_END = ("Favorites", "Longshot Fader", "Sharp Picker", "Sharp Picker Lite", "Bundle Bot",
               "Whale Follower", "Consistency Checker", "Steam Chaser", "Deadline Decay", "Revenge Bot",
               "Rise Holder", "Dip Holder", "ESPN Odds Picker",
               "CFB Dog Bot", "CBB Home Value Bot", "Injury News Bot", "Fade the Public Bot",
               "LIVE Rise Soccer", "LIVE Fade NBA")


def _hold_to_end(bot):
    """Hold-to-result bots, including every hidden test bot ("Lab: ...")."""
    return bot in HOLD_TO_END or (bot or "").startswith("Lab: ")

# "more than 221.5", "at least 3", "above 90,000": the number in a ladder question
LADDER_RE = re.compile(r"\b(more than|at least|above|greater than|higher than)\s+\$?([0-9][0-9,]*(?:\.[0-9]+)?)", re.I)
LADDER_FLIP = re.compile(r"\b(under|fewer|less than|below|lower than|not)\b", re.I)  # YES would mean the opposite
DEADLINE_RE = re.compile(r"\b(by|before)\b", re.I)
NOT_DEADLINE = re.compile(r"(\bbtc\b|bitcoin|\beth\b|ethereum|solana|\bsol\b|\bxrp\b|doge|crypto|price|"
                          r"above|below|up or down|higher|lower|close at|\$|%|temperature|weather|"
                          r"rain|snow|degrees|game|match|score|win the)", re.I)   # these wait for the final result


# Markets that are really coin flips or live games in disguise (Favorites skips these)
# Coin-flip-like markets. NOT "upcoming"/"scheduled for": real NFL/NBA games use those words too.
COIN_FLIP_WORDS = re.compile(r"(up or down|table.tennis|esports|e-sports|ebattles|ebasketball|efootball|ehockey|"
                             r"esoccer|\bnba ?2k|\bmadden|\b(?:game|map) \d+ winner\b|counter.?strike|\bcs2\b|valorant|league of legends|"
                             r"\bdota\b|overwatch|rocket league|natus vincere|\(\w{3,}\) vs\.? [^()\-]+\(\w{3,}\)|"
                             r"\b(btc|eth|sol|xrp|doge|bitcoin|ethereum|solana)\b|price at|price on)", re.I)


LIVE_WORDS = re.compile(r"\b(quarter|half|halftime|period|inning|innings|sets?|maps?|tiebreak|"
                        r"next score|next goal|next point|to score first|first team to score|live)\b", re.I)


def fee(price, coef):
    return coef * price * (1.0 - price)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# Season-long / future markets. Polymarket sometimes gives these a "game start" (the next game),
# so the start date alone can't tell them apart from one game.
SEASON_WORDS = re.compile(r"regular season|season (win|points|passing|rushing|receiving)|win total|"
                          r"playoff|qualifier|champion|to win the|finishers|top \d|weeks? \d+ ?-|"
                          r"relegat|mvp|award|of the year|division winner|conference to win|fantasy|"
                          r"\b\d{3,4}(\.5)?\+", re.I)
ONE_GAME = re.compile(r"\bvs?\.?\s|\s@\s|\bagainst\b|\bbeat\b|\bcover\b", re.I)


def one_game(title):
    """True only for a bet on a single game / match (not a season-long future)."""
    t = title or ""
    return bool(ONE_GAME.search(t)) and not SEASON_WORDS.search(t)


STAKE_CHANGED = 1796164200   # 2026-12-01 16:30 Central: bets went from $25 to $10


class PaperDesk:
    def __init__(self, con, cfg):
        self.con = con
        self.cfg = cfg
        v = None
        try:
            v = con.execute("SELECT v FROM paper_wallet WHERE k='version'").fetchone()
        except Exception:
            pass
        if not v or v[0] < 5:
            # Version 3: honest fills (order book, no crumbs, real results). Start the practice over.
            con.executescript("DROP TABLE IF EXISTS paper_wallet; DROP TABLE IF EXISTS paper_positions; "
                              "DROP TABLE IF EXISTS paper_equity;")
        con.executescript(PAPER_SCHEMA)
        if not con.execute("SELECT 1 FROM paper_wallet WHERE k='version'").fetchone():
            each = float(cfg.get("paper_start_cash", 1500)) / 4.0  # every bot gets $375
            total = each * len(BOTS)
            con.execute("INSERT INTO paper_wallet VALUES ('version', 5)")
            con.execute("INSERT INTO paper_wallet VALUES ('start', ?)", (total,))
            for bot in BOTS:
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("cash:" + bot, each))
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("start:" + bot, each))
            con.commit()
        each = float(cfg.get("paper_start_cash", 1500)) / 4.0  # every bot gets the same $375
        added = False
        # One-time split (Dec 1): Favorites' old-rules bets move to their own paused bot, for the record,
        # and Favorites starts fresh with the fixed rules. Nothing is deleted.
        if (not con.execute("SELECT 1 FROM paper_wallet WHERE k='done:favorites_split'").fetchone()
                and con.execute("SELECT 1 FROM paper_wallet WHERE k='cash:Favorites'").fetchone()):
            old_bot = "Favorites (old rules)"
            cash_old = con.execute("SELECT v FROM paper_wallet WHERE k='cash:Favorites'").fetchone()[0]
            start_old = con.execute("SELECT v FROM paper_wallet WHERE k='start:Favorites'").fetchone()[0]
            con.execute("UPDATE paper_positions SET bot=? WHERE bot='Favorites'", (old_bot,))
            try:
                con.execute("UPDATE paper_bot_equity SET bot=? WHERE bot='Favorites'", (old_bot,))
            except sqlite3.Error:
                pass
            con.execute("INSERT OR REPLACE INTO paper_wallet VALUES (?, ?)", ("cash:" + old_bot, cash_old))
            con.execute("INSERT OR REPLACE INTO paper_wallet VALUES (?, ?)", ("start:" + old_bot, start_old))
            con.execute("UPDATE paper_wallet SET v=? WHERE k='cash:Favorites'", (each,))
            con.execute("UPDATE paper_wallet SET v=? WHERE k='start:Favorites'", (each,))
            con.execute("INSERT INTO paper_wallet VALUES ('done:favorites_split', 1)")
            log.info("split Favorites: old bets kept under '%s', Favorites restarted at $%.0f", old_bot, each)
            added = True
        try:
            self._holder_cleanup(con)
        except Exception as e:   # never let a one-time cleanup stop the robot from starting
            log.warning("holder cleanup skipped: %s", e)
        try:   # every bot's old $25 bets (before the Dec 1 switch to $10) -> $10
            for (b,) in con.execute("SELECT DISTINCT bot FROM paper_positions").fetchall():
                self._resize_old_bets(con, b)
        except Exception as e:
            log.warning("resize skipped: %s", e)
        try:
            self._futures_cleanup(con)
        except Exception as e:
            log.warning("futures cleanup skipped: %s", e)
        try:
            self._esports_cleanup(con)
        except Exception as e:
            log.warning("esports cleanup skipped: %s", e)
        for bot in BOTS:
            if not con.execute("SELECT 1 FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone():
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("cash:" + bot, each))
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("start:" + bot, each))
                added = True
        if added:  # the overall starting total is all the bots' starting money added up
            con.execute("UPDATE paper_wallet SET v=(SELECT SUM(v) FROM paper_wallet WHERE k LIKE 'start:%') "
                        "WHERE k='start'")
            con.commit()
        try:     # closing price (just before the game starts): the fast test of a real edge (CLV)
            con.execute("ALTER TABLE paper_positions ADD COLUMN close_px REAL")
        except Exception:
            pass
        self.last_equity = 0.0
        self.enabled = set(cfg.get("paper_bots", list(BOTS)))
        self.book_fn = None   # set by the lab: slug -> order book
        self.skipped = {}     # why bots didn't buy, for the dashboard
        try:   # keep the counts across restarts
            row = con.execute("SELECT v FROM status WHERE k='paper_skipped'").fetchone()
            if row and row[0]:
                self.skipped = {k: int(v) for k, v in json.loads(row[0]).items()}
        except Exception:
            pass
        self._books = {}      # slug -> (time, book): don't ask for the same book twice in one scan

    def _value_locked_groups(self):
        """
        Consistency Checker pairs and Bundle Bot bundles are bought together, and at least one leg
        MUST pay $1 per contract. Selling each leg alone right now (in a quiet market) looks bad,
        but the honest value of the group is never below what it's guaranteed to pay at the end.
        """
        groups = {}
        for r in self.con.execute("SELECT id, bot, why, opened_ts, qty, mark_px FROM paper_positions "
                                  "WHERE status='open' AND bot IN ('Consistency Checker', 'Bundle Bot')"):
            groups.setdefault((r[1], r[2], round(r[3] or 0)), []).append(r)
        for (bot, why, _ts), legs in groups.items():
            n_total = 2 if bot == "Consistency Checker" else None
            if bot == "Bundle Bot":
                m = re.search(r"\((\d+) of (\d+)", why or "")
                n_total = int(m.group(2)) if m else None
            if not n_total or len(legs) < n_total:
                continue   # a leg already finished: the rest is valued normally
            qty = min(l[4] or 0 for l in legs)
            worth = sum((l[4] or 0) * (l[5] or 0) for l in legs)
            floor = qty * 1.0
            if worth >= floor or worth <= 0:
                continue
            scale = floor / worth
            for l in legs:
                self.con.execute("UPDATE paper_positions SET mark_px=? WHERE id=?", (min(1.0, (l[5] or 0) * scale), l[0]))

    def _esports_cleanup(self, con):
        """
        One time: bets on video-game versions of real teams (ebasketball etc.) were bought only because
        of a matching bug. Cancel them and give the money back, open or finished. They stay listed.
        """
        if con.execute("SELECT 1 FROM paper_wallet WHERE k='done:esports_cleanup'").fetchone():
            return
        esports = re.compile(r"ebasketball|efootball|ehockey|esoccer|ebattles|esports|e-sports|\bnba ?2k|\bmadden|"
                             r"\(\w{3,}\) vs\.? [^()\-]+\(\w{3,}\)", re.I)
        bots = ("Sharp Picker", "Sharp Picker Lite", "Steam Chaser", "ESPN Odds Picker", "Revenge Bot",
                "Rise Holder", "Dip Holder", "Favorites", "Longshot Fader", "Whale Follower", "Store Bot")
        n = 0
        for r in con.execute("SELECT id, bot, status, cost, pnl, title FROM paper_positions WHERE bot IN (%s)"
                             % ",".join("?" * len(bots)), bots).fetchall():
            if not esports.search(r[5] or ""):
                continue
            if r[2] == "open":
                back = r[3] or 0.0                     # never finished: return what it cost
            else:
                back = -(r[4] or 0.0)                  # finished: undo its profit or loss
            con.execute("UPDATE paper_positions SET status='closed', closed_ts=COALESCE(closed_ts, ?), pnl=0, "
                        "exit_px=entry_px, exit_fee=0, exit_why='cancelled: matched to a video-game match by "
                        "mistake (bug), money returned' WHERE id=?", (time.time(), r[0]))
            con.execute("UPDATE paper_wallet SET v=v+? WHERE k=?", (back, "cash:" + r[1]))
            n += 1
        con.execute("INSERT INTO paper_wallet VALUES ('done:esports_cleanup', ?)", (n,))
        if n:
            log.info("cancelled %d bets made by the e-sports matching bug", n)

    def _resize_old_bets(self, con, bot, new_stake=10.0):
        """
        One time: early bets were $25 each, now $10. Shrink that bot's old $25 bets to $10 so its
        record is fair (every number on the bet - contracts, cost, fees, profit - scaled the same way).
        """
        flag = "done:resize:" + bot
        if con.execute("SELECT 1 FROM paper_wallet WHERE k=?", (flag,)).fetchone():
            return
        n, cash_change = 0, 0.0
        for pid, status, qty, cost, efee, xfee, pnl, why in con.execute(
                "SELECT id, status, qty, cost, entry_fee, exit_fee, pnl, exit_why FROM paper_positions "
                "WHERE bot=? AND cost > ? AND opened_ts < ?", (bot, new_stake * 1.5, STAKE_CHANGED)).fetchall():
            if (why or "").startswith("cancelled"):
                continue
            f = new_stake / cost
            if status == "open":
                cash_change += cost - cost * f            # less money tied up in the bet
            else:
                cash_change += (pnl or 0) * f - (pnl or 0)  # smaller win / smaller loss
            con.execute("UPDATE paper_positions SET qty=?, cost=?, entry_fee=?, exit_fee=?, pnl=?, "
                        "exit_why=CASE WHEN exit_why IS NULL THEN NULL ELSE exit_why || ' (resized $25 -> $10)' END "
                        "WHERE id=?", ((qty or 0) * f, cost * f, (efee or 0) * f,
                                       None if xfee is None else xfee * f, None if pnl is None else pnl * f, pid))
            n += 1
        con.execute("UPDATE paper_wallet SET v=v+? WHERE k=?", (cash_change, "cash:" + bot))
        con.execute("INSERT INTO paper_wallet VALUES (?, ?)", (flag, n))
        if n:
            log.info("resized %d old $25 bets of %s to $%.0f (cash %+.2f)", n, bot, new_stake, cash_change)

    def _futures_cleanup(self, con):
        """One time (Dec 2): Holders still bought season-long futures. Cancel the open ones, refund."""
        if con.execute("SELECT 1 FROM paper_wallet WHERE k='done:futures_cleanup'").fetchone():
            return
        n = 0
        for pid, bot, cost, title in con.execute(
                "SELECT id, bot, cost, title FROM paper_positions WHERE status='open' "
                "AND bot IN ('Rise Holder','Dip Holder')").fetchall():
            if one_game(title):
                continue
            con.execute("UPDATE paper_positions SET status='closed', closed_ts=?, exit_px=entry_px, exit_fee=0, "
                        "pnl=0, exit_why='cancelled: season-long bet bought by a bug (fixed Dec 2), money returned' "
                        "WHERE id=?", (time.time(), pid))
            con.execute("UPDATE paper_wallet SET v=v+? WHERE k=?", (cost, "cash:" + bot))
            n += 1
        con.execute("INSERT INTO paper_wallet VALUES ('done:futures_cleanup', ?)", (n,))
        if n:
            log.info("cancelled %d season-long Holder bets", n)

    def _holder_cleanup(self, con):
        if con.execute("SELECT 1 FROM paper_wallet WHERE k='done:holder_cleanup'").fetchone():
            return
        if True:
            bad = []
            for r in con.execute("SELECT p.id, p.bot, p.cost, p.title, m.end_date FROM paper_positions p "
                                 "LEFT JOIN markets m ON m.slug=p.slug WHERE p.status='open' "
                                 "AND p.bot IN ('Rise Holder','Dip Holder')").fetchall():
                end = parse_ts(r[4])
                if (not end or end > time.time() + 3 * 86400) or COIN_FLIP_WORDS.search(r[3] or ""):
                    bad.append(r)
            for pid, bot, cost, _title, _end in bad:
                con.execute("UPDATE paper_positions SET status='closed', closed_ts=?, exit_px=entry_px, exit_fee=0, "
                            "pnl=0, exit_why='cancelled: bought by a bug (fixed Dec 1), money returned' "
                            "WHERE id=?", (time.time(), pid))
                con.execute("UPDATE paper_wallet SET v=v+? WHERE k=?", (cost, "cash:" + bot))
            con.execute("INSERT INTO paper_wallet VALUES ('done:holder_cleanup', ?)", (len(bad),))
            if bad:
                log.info("cancelled %d Holder bets made by the futures/fake-price bug", len(bad))

    def book(self, slug):
        if not self.book_fn:
            return None
        hit = self._books.get(slug)
        if hit and time.time() - hit[0] < 20:
            return hit[1]
        b = self.book_fn(slug)
        self._books[slug] = (time.time(), b)
        if len(self._books) > 500:
            self._books.clear()
        return b

    def _skip(self, why):
        day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 6 * 3600))   # Central-time day
        if getattr(self, "_skip_day", None) != day:
            if getattr(self, "_skip_day", None) is not None:
                self.skipped = {}          # new day: start counting again
            self._skip_day = day
        self.skipped[why] = self.skipped.get(why, 0) + 1

    def real_best(self, book, side, min_qty):
        """Best real (not crumb) YES price on one side of the book: 'bids' or 'asks'."""
        for px, q in book[side]:
            if q >= min_qty and 0.01 <= px <= 0.99:
                return px
        return None

    # ---- wallet --------------------------------------------------------- #
    def cash(self, bot=None):
        if bot:
            return self.con.execute("SELECT v FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone()[0]
        return self.con.execute("SELECT SUM(v) FROM paper_wallet WHERE k LIKE 'cash:%'").fetchone()[0]

    def _add_cash(self, bot, amount):
        self.con.execute("UPDATE paper_wallet SET v=v+? WHERE k=?", (amount, "cash:" + bot))

    def open_count(self, bot):
        return self.con.execute("SELECT COUNT(*) FROM paper_positions WHERE bot=? AND status='open'",
                                (bot,)).fetchone()[0]

    def holds(self, bot, slug):
        return self.con.execute("SELECT 1 FROM paper_positions WHERE bot=? AND slug=? AND status='open'",
                                (bot, slug)).fetchone() is not None

    def game_count(self, bot, game):
        if not game:
            return 0
        return self.con.execute("SELECT COUNT(*) FROM paper_positions WHERE bot=? AND game=? AND status='open'",
                                (bot, game)).fetchone()[0]

    # ---- buying and selling --------------------------------------------- #
    def buy(self, bot, p, side, hold_seconds, why, t, title=None, url=None, game=None, stake=None):
        """
        Buy YES or NO on market p for about the standard stake. Like real life, it can
        only buy contracts that are actually for sale in the order book, and pays
        more for each extra price level it has to reach. Returns True if bought.
        """
        if bot not in self.enabled:
            return False
        if self.holds(bot, p["slug"]) or self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 15):
            return False
        cap = self.cfg.get("paper_max_per_game", 2)
        if _hold_to_end(bot) and bot not in ("Consistency Checker", "Bundle Bot"):
            cap = self.cfg.get("hold_max_per_game", 1)   # one bet per game: no stacking one game 7 ways
        if self.game_count(bot, game) >= cap:
            return False  # spread bets out: one game can't sink a bot
        seen = p["ask"] if side == "YES" else 1.0 - p["bid"]
        if not (0.02 <= seen <= 0.98):
            return False
        coef = p.get("fee_coef") if p.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
        budget = min(float(stake if stake else self.cfg.get("paper_stake", 25)), self.cash(bot))

        book = self.book(p["slug"])
        if book is None:
            self._skip("no order book")
            return False  # can't see what's really for sale: don't pretend
        levels = book["asks"] if side == "YES" else [(1.0 - px, q) for px, q in book["bids"]]
        levels = sorted(l for l in levels if 0.02 <= l[0] <= 0.98)
        if not levels:
            self._skip("nothing for sale")
            return False
        best = levels[0][0]
        if best > seen + 0.03:
            self._skip("price moved before buying")
            return False
        max_px = best + self.cfg.get("paper_max_slippage", 0.02)
        qty, cost, fees = 0, 0.0, 0.0
        for px, avail in levels:
            if px > max_px:
                break
            per = px + fee(px, coef)
            n = math.floor(min(avail, (budget - cost) / per) * 100) / 100.0  # 0.01-contract steps
            if n <= 0:
                break
            qty += n
            cost += n * per
            fees += n * fee(px, coef)
        min_fill = self.cfg.get("paper_min_fill", 0.5) * budget
        if cost < min_fill:
            # Only crumbs for sale at this price (e.g. 0.01 of a contract): not a real chance
            self._skip("only crumbs for sale")
            return False

        # The REAL toll: what real buyers (not crumbs) would pay us back right now.
        # If they're far below what we're paying, we'd lose the gap the moment we buy.
        exit_side = book["bids"] if side == "YES" else [(1.0 - px, q) for px, q in book["asks"]]
        exit_side = sorted(exit_side, reverse=True)
        enough = max(1.0, 0.5 * qty)
        real_exit = next((px for px, q in exit_side if q >= enough), None)
        avg_in = (cost - fees) / qty
        max_toll = self.cfg.get("paper_max_real_toll_cents", 3) / 100.0
        if bot in FLIPPERS:
            max_toll = self.cfg.get("flip_max_toll_cents", 2) / 100.0
            enough = qty  # real buyers must be able to take ALL of it back
            real_exit = next((px for px, q in exit_side if q >= enough), None)
            if book.get("traded", 0) < self.cfg.get("flip_min_traded", 2000):
                self._skip("flip: too quiet")
                return False
        if bot == "Longshot Fader" and book.get("traded", 0) < self.cfg.get("longshot_min_traded", 100):
            self._skip("longshot: too quiet")
            return False
        if (bot in ("Rise Holder", "Dip Holder", "ESPN Odds Picker") or bot.startswith("Lab: ")) and book.get("traded", 0) < self.cfg.get(
                "holder_min_traded", 100):
            self._skip("%s: too quiet" % bot.split()[0].lower())
            return False
        if bot == "Revenge Bot" and book.get("traded", 0) < self.cfg.get("revenge_min_traded", 100):
            self._skip("revenge: too quiet")
            return False
        if bot == "Favorites" and book.get("traded", 0) < self.cfg.get("favorites_min_traded", 100):
            self._skip("favorites: too quiet")
            return False
        if not hold_seconds and _hold_to_end(bot) and (
                real_exit is None or avg_in - real_exit > self.cfg.get("hold_max_gap_cents", 8) / 100.0):
            # Real buyers pay far less than this "price": it's made of a few tiny orders, not a real market
            self._skip("fake price (real buyers pay much less)")
            return False
        if hold_seconds and (real_exit is None or avg_in - real_exit > max_toll):
            # (Favorites holds to the end, so for it only the price paid matters)
            self._skip("real toll too big")
            return False
        avg = (cost - fees) / qty
        self._add_cash(bot, -cost)
        self.con.execute(
            "INSERT INTO paper_positions(bot, slug, title, url, game, side, qty, entry_px, entry_fee, cost, "
            "opened_ts, exit_after, why, mark_px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot, p["slug"], title or p["title"], url, game, side, qty, avg, fees,
             cost, t, (t + hold_seconds) if hold_seconds else None, why, self._mark(p, side)))
        log.info("PAPER %s bought %.2f %s @ %.3f ($%.2f)  %s", bot, qty, side, avg, cost,
                 (title or p["title"])[:60])
        if getattr(self, "on_buy", None):
            try:
                self.on_buy(bot, p, side, title or p["title"])
            except Exception as e:
                log.warning("real-money hook problem: %s", e)
        return True

    def sell_price(self, pos, mark, coef):
        """
        What selling all of a position would really fetch, walking down the order
        book. Contracts nobody wants to buy get a pessimistic price.
        Returns (average price, total fee).
        """
        book = self.book(pos["slug"])
        slip = self.cfg.get("paper_max_slippage", 0.02)
        if book is None:
            px = max(0.0, mark - 0.01)
            return px, pos["qty"] * fee(px, coef)
        levels = book["bids"] if pos["side"] == "YES" else [(1.0 - px, q) for px, q in book["asks"]]
        levels = sorted(levels, reverse=True)
        # Measure from the best price where a real amount is wanted, not a crumb
        need = min(1.0, pos["qty"])
        real = [px for px, q in levels if q >= need]
        floor = (real[0] - slip) if real else max(0.0, mark - slip)
        left, got, fees = pos["qty"], 0.0, 0.0
        for px, avail in levels:
            if px < floor or left <= 0:
                break
            n = min(left, avail)
            got += n * px
            fees += n * fee(px, coef)
            left -= n
        if left > 0:  # not enough buyers: the rest goes at a worse price
            px = max(0.0, floor - slip)
            got += left * px
            fees += left * fee(px, coef)
        return got / pos["qty"], fees

    def is_live(self, p, title, t):
        """True for games being played right now: their prices swing wildly."""
        if not self.cfg.get("paper_skip_live", True):
            return False
        if LIVE_WORDS.search(title or ""):
            return True
        start = parse_ts(p.get("game_start"))
        return bool(start and start <= t <= start + 5 * 3600)

    def toll_cents(self, p):
        """Buy/sell gap plus a fee on the way in and out, in cents per contract."""
        coef = p.get("fee_coef") if p.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
        return (p["ask"] - p["bid"]) * 100 + 2 * fee(p["mid"], coef) * 100

    @staticmethod
    def _mark(p, side):
        """What one contract could be sold for right now."""
        return p["bid"] if side == "YES" else 1.0 - p["ask"]

    def _close(self, pos, px, fee_paid, why, t):
        proceeds = pos["qty"] * px - fee_paid
        pnl = proceeds - pos["cost"]
        self._add_cash(pos["bot"], proceeds)
        self.con.execute(
            "UPDATE paper_positions SET status='closed', closed_ts=?, exit_px=?, exit_fee=?, pnl=?, "
            "exit_why=?, mark_px=? WHERE id=?", (t, px, fee_paid, pnl, why, px, pos["id"]))
        log.info("PAPER %s sold %s %s @ %.2f  pnl %+.2f (%s)", pos["bot"], pos["side"],
                 pos["title"][:50], px, pnl, why)

    # ---- bots: reacting to signals ---------------------------------------- #
    def on_signal(self, kind, tag, direction, p, t, title, url, gap_target=None, game=None, move_c=0.0):
        if direction == 0:
            return
        end = parse_ts(p.get("end"))
        live = self.is_live(p, title, t) or bool(end and end - t < self.cfg.get("paper_min_hours_left", 12) * 3600)
        spread_c = (p["ask"] - p["bid"]) * 100
        if spread_c > self.cfg.get("paper_max_toll_cents", 1) + 0.01:
            return  # toll too big: it eats the profit
        toll = self.toll_cents(p)
        follow = "YES" if direction > 0 else "NO"
        fade = "NO" if direction > 0 else "YES"
        if (kind == "line move" and not tag.startswith("jumped to 50c") and not live
                and (p.get("category") or "").lower() == "sports"
                and abs(move_c) >= self.cfg.get("flip_min_move_cents", 5)):
            hold = self.cfg.get("flip_hold_minutes", 120) * 60
            dip_side = "YES" if direction < 0 else "NO"   # buy whatever just got cheaper
            self.buy("Dip Flipper", p, dip_side, hold, "moved %+.0fc, betting it bounces back" % move_c,
                     t, title, url, game)
            self.buy("Rise Flipper", p, follow, hold, "moved %+.0fc, betting it keeps going" % move_c,
                     t, title, url, game)
            # Same trigger, but hold to the result: one fee instead of two.
            # Only bets that finish within 3 days (no season-long futures), no coin flips / esports.
            # A game market's "end date" can be weeks after the game: use the game's start when known
            finish = parse_ts(p.get("game_start")) or end
            if (finish and finish <= t + self.cfg.get("holder_max_days", 3) * 86400
                    and not COIN_FLIP_WORDS.search(title or "") and not p.get("tt") and one_game(title)):
                cap = self.cfg.get("holder_max_price", 0.90)     # above 90c: risks a lot to win a few cents
                side_px = lambda s: p["ask"] if s == "YES" else 1 - p["bid"]
                if side_px(dip_side) <= cap:
                    self.buy("Dip Holder", p, dip_side, None, "moved %+.0fc, betting the cheaper side wins" % move_c,
                             t, title, url, game)
                if side_px(follow) <= cap:
                    self.buy("Rise Holder", p, follow, None, "moved %+.0fc, betting the move was right" % move_c,
                             t, title, url, game)
        if kind == "line move" and not tag.startswith("jumped to 50c"):
            if abs(move_c) < max(10.0, 3 * toll):
                return  # the move must be big enough to pay the toll several times over
            mom, snap = ("Momentum Live", "Snapback Live") if live else ("Momentum", "Snapback")
            hold = self.cfg.get("paper_live_hold_minutes", 10) * 60 if live else 3600
            self.buy(mom, p, follow, hold, "jumped %+.0fc, betting it keeps going" % move_c,
                     t, title, url, game)
            self.buy(snap, p, fade, hold, "jumped %+.0fc, betting it bounces back" % move_c,
                     t, title, url, game)
        elif kind.startswith("gap vs") and not live:
            if abs(move_c) < toll + 2:
                return  # the gap must be bigger than the toll
            why = "%s: %s" % (kind, tag)
            if gap_target is not None:
                why += " (their price %.0fc)|target=%.4f" % (gap_target * 100, gap_target)
            self.buy("Copycat", p, follow, 86400, why, t, title, url, game)

    # ---- every scan --------------------------------------------------------- #
    def update(self, current, t, full_title, market_url, settles, game_of=None):
        """current: slug -> market; settles: slug -> final price for finished markets."""
        self.fix_late_results(t)
        positions = [dict(r) for r in self.con.execute(
            "SELECT * FROM paper_positions WHERE status='open'")]
        for pos in positions:
            p = current.get(pos["slug"])
            coef = self.cfg.get("fee_coefficient", 0.07)
            if p is None:
                s = settles.get(pos["slug"])
                if s is not None:  # market finished: paid $1 per winning contract, $0 otherwise
                    px = s if pos["side"] == "YES" else 1.0 - s
                    self._close(pos, px, 0.0, "market ended (%s)" % ("won" if px >= 0.98 else "lost" if px <= 0.02 else "settled at %.0fc: Polymarket's fair price (player sat out / event changed)" % (px * 100)), t)
                    continue
                seen = self.con.execute("SELECT last_seen FROM markets WHERE slug=?", (pos["slug"],)).fetchone()
                gone_for = t - seen[0] if seen and seen[0] else 0
                wait_h = (self.cfg.get("paper_favorites_wait_hours", 48) if _hold_to_end(pos["bot"])
                          else self.cfg.get("paper_stale_hours", 4))
                if gone_for > wait_h * 3600:
                    # Closed, but no official result yet: sell at the last price we saw
                    # so the bot isn't frozen (no fee, since this is only bookkeeping)
                    self._close(pos, pos["mark_px"] or 0.0, 0.0, "market closed, no result yet (last price)", t)
                continue
            if p.get("fee_coef") is not None:
                coef = p["fee_coef"]
            top = self._mark(p, pos["side"])
            if pos.get("close_px") is None:      # remember the price right as the game starts (CLV)
                gs = parse_ts(p.get("game_start"))
                if gs and gs <= t <= gs + 1800 and p.get("mid"):
                    close = p["mid"] if pos["side"] == "YES" else 1.0 - p["mid"]
                    self.con.execute("UPDATE paper_positions SET close_px=? WHERE id=?", (close, pos["id"]))
            # "Worth now" = what real buyers on the order book would pay for the whole
            # position, not the top price (which can be a 0.01-contract crumb)
            sell_px, sell_fees = self.sell_price(pos, top, coef) if self.book_fn else (top, None)
            mark = sell_px
            self.con.execute("UPDATE paper_positions SET mark_px=? WHERE id=?", (mark, pos["id"]))
            reason = None
            if pos["bot"] in FLIPPERS:
                # (net_c = profit after fees, kept for reference)
                price_move_c = (sell_px - pos["entry_px"]) * 100
                fees_c = ((pos["entry_fee"] or 0) + (sell_fees or 0)) / pos["qty"] * 100
                net_c = price_move_c - fees_c
                # Win line and loss line are the SAME distance from the buy price (fair test).
                # Fees still come out of the profit, so a win nets less than the move.
                if price_move_c >= self.cfg.get("flip_target_move_cents", 6):
                    reason = "hit profit target"
                elif price_move_c <= -self.cfg.get("flip_stop_move_cents", 6):
                    reason = "hit stop loss"
            if pos["bot"] == "Store Bot" and not reason:
                done = self._store_exit(pos, sell_px, t)
                if done == "sold":
                    continue
                reason = done
            if reason:
                pass
            elif pos["exit_after"] and t >= pos["exit_after"]:
                reason = "time is up"
            elif pos["bot"] == "Copycat" and "|target=" in (pos["why"] or ""):
                target = float(pos["why"].split("|target=")[1])
                if abs(p["mid"] - target) <= 0.01:
                    reason = "gap closed"
            if reason:
                if sell_fees is None:
                    sell_px, sell_fees = self.sell_price(pos, top, coef)
                self._close(pos, sell_px, sell_fees, reason, t)

        # Favorites bot looks for likely winners ending soon
        if "Favorites" in self.enabled:
            bought = 0
            soon = t + self.cfg.get("favorites_max_days", 5) * 86400
            for slug, p in current.items():
                if bought >= 3 or self.open_count("Favorites") >= self.cfg.get("paper_max_open_per_bot", 15):
                    break
                end = parse_ts(p.get("end"))
                if not end or not (t + 6 * 3600 < end <= soon):
                    continue  # too far away, or so close it's basically a live game
                if COIN_FLIP_WORDS.search(full_title(slug, p.get("title") or "")) or p.get("tt"):
                    continue  # crypto up/down, table tennis, esports: coin flips, not "likely winners"
                title = full_title(slug, p["title"])
                if self.is_live(p, title, t):
                    continue
                if (p.get("category") or "").lower() == "sports":
                    # Sports: only well before a KNOWN start time (no matches about to start or already going)
                    start = parse_ts(p.get("game_start"))
                    if not start or start < t + self.cfg.get("favorites_min_hours_before_start", 2) * 3600:
                        continue
                if self.cfg.get("favorites_min_price", 0.80) <= p["ask"] <= 0.95 and (p["ask"] - p["bid"]) * 100 <= self.cfg.get("paper_max_toll_cents", 1) + 0.01:
                    if self.buy("Favorites", p, "YES", None, "priced %.0fc, ends soon" % (p["ask"] * 100), t,
                                title, market_url(slug),
                                game_of(slug) if game_of else None):
                        bought += 1

        if "Longshot Fader" in self.enabled:
            self._longshots(current, t, full_title, market_url, game_of)
        self.whale_watch(current, t, full_title, market_url, game_of)
        self.consistency_check(current, t, full_title, market_url)
        self.deadline_decay(current, t, full_title, market_url)
        if "Store Bot" in self.enabled:
            self._store_orders(current, t)
            self._store_new_offers(current, t, full_title, market_url, game_of)

        self._value_locked_groups()

        # Equity snapshot every 5 minutes, for the chart
        if t - self.last_equity >= 300:
            self.last_equity = t
            eq, cash = self.equity()
            self.con.execute("INSERT OR REPLACE INTO paper_equity VALUES (?,?,?)", (t, eq, cash))
            # Per-bot value too, for the P&L page's history chart
            for bot in BOTS:
                st = self.con.execute("SELECT v FROM paper_wallet WHERE k=?", ("start:" + bot,)).fetchone()
                if not st:
                    continue
                held = self.con.execute("SELECT COALESCE(SUM(qty*mark_px),0) FROM paper_positions "
                                        "WHERE bot=? AND status='open'", (bot,)).fetchone()[0]
                self.con.execute("INSERT OR REPLACE INTO paper_bot_equity VALUES (?,?,?,?)",
                                 (t, bot, self.cash(bot) + held, st[0]))
            self.con.execute("DELETE FROM paper_bot_equity WHERE ts < ?", (t - 30 * 86400,))

    def fix_late_results(self, t):
        """
        Bets that were closed at the 'last price' because no result had come yet:
        once the real result arrives, redo them with the real payout (win $1 / lose $0).
        """
        try:
            rows = [dict(r) for r in self.con.execute(
                "SELECT p.*, m.settle AS settle FROM paper_positions p JOIN markets m ON m.slug=p.slug "
                "WHERE p.status='closed' AND p.exit_why LIKE 'market closed, no result%' "
                "AND m.settle IS NOT NULL")]
        except Exception:
            return
        for pos in rows:
            px = pos["settle"] if pos["side"] == "YES" else 1.0 - pos["settle"]
            new_pnl = pos["qty"] * px - pos["cost"]
            self._add_cash(pos["bot"], new_pnl - (pos["pnl"] or 0.0))
            why = "market ended (%s, result came late)" % ("won" if px >= 0.98 else "lost" if px <= 0.02 else "settled at %.0fc" % (px * 100))
            self.con.execute("UPDATE paper_positions SET exit_px=?, exit_fee=0, pnl=?, exit_why=?, mark_px=? "
                             "WHERE id=?", (px, new_pnl, why, px, pos["id"]))
            log.info("PAPER %s late result for %s: %+.2f -> %+.2f", pos["bot"], pos["title"][:50],
                     pos["pnl"] or 0.0, new_pnl)

    # ---- Sharp Picker ------------------------------------------------------ #
    def sharp_bets(self, matches, current, t, full_title, market_url, game_of):
        """matches: [(slug, team, fair chance, game, fresh)] from the sportsbooks."""
        seen = []
        for m in matches:
            slug, team, fair, game, fresh = m[:5]
            p = current.get(slug)
            if not p:
                continue
            coef = p.get("fee_coef") if p.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
            yes_px, no_px = p["ask"], 1.0 - p["bid"]
            edge_yes = fair - yes_px - fee(yes_px, coef)
            edge_no = (1.0 - fair) - no_px - fee(no_px, coef)
            side, edge, px = ("YES", edge_yes, yes_px) if edge_yes >= edge_no else ("NO", edge_no, no_px)
            seen.append({"slug": slug, "team": team, "game": game, "fair": fair, "bid": p["bid"], "ask": p["ask"],
                         "side": side, "edge": edge, "p": p, "px": px})
        # Steam Chaser: only teams whose sportsbook chance just jumped (moved toward them)
        if "Steam Chaser" in self.enabled:
            bot, bought = "Steam Chaser", 0
            min_move = self.cfg.get("steam_min_move", 0.03)
            for m, s in zip([m for m in matches if m[0] in current], seen):
                moved = m[5] if len(m) > 5 else 0.0
                buy_team = (s["side"] == "YES" and moved >= min_move) or (s["side"] == "NO" and moved <= -min_move)
                if not m[4] or not buy_team or s["edge"] < self.cfg.get("steam_min_edge_cents", 1) / 100.0:
                    continue
                if not (0.10 <= s["px"] <= 0.90) or bought >= 3:
                    continue
                why = "sportsbooks moved %s %+.0f pts to %.0f%%, Polymarket %s still %.0fc" % (
                    m[1], moved * 100, m[2] * 100, s["side"], s["px"] * 100)
                if self.buy(bot, s["p"], s["side"], None, why, t, full_title(m[0], s["p"].get("title") or ""),
                            market_url(m[0]), game_of(m[0]) if game_of else None):
                    bought += 1
        for bot, edge_key, default in (("Sharp Picker", "sharp_min_edge_cents", 4),
                                       ("Sharp Picker Lite", "sharp_lite_min_edge_cents", 2)):
            if bot not in self.enabled:
                continue
            min_edge = self.cfg.get(edge_key, default) / 100.0
            bought = 0
            for m, s in zip([m for m in matches if m[0] in current], seen):
                slug, team, fair, game, fresh = m[:5]
                if not fresh or s["edge"] < min_edge or not (0.10 <= s["px"] <= 0.90) or bought >= 3:
                    continue
                if self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 15):
                    break
                why = "sportsbooks say %s %.0f%%, Polymarket %s %.0fc (edge %.0fc after fee)" % (
                    team, fair * 100, s["side"], s["px"] * 100, s["edge"] * 100)
                if self.buy(bot, s["p"], s["side"], None, why, t, full_title(slug, s["p"].get("title") or ""),
                            market_url(slug), game_of(slug) if game_of else None):
                    bought += 1
        for s in seen:
            s.pop("p", None)
            s.pop("px", None)
        return seen

    # ---- ESPN Odds Picker ------------------------------------------------------- #
    def odds_bets(self, bot, matches, current, t, full_title, market_url, game_of, min_edge_c):
        """Like the Sharp Picker: matches carry each team's fair chance from sportsbook odds."""
        if bot not in self.enabled:
            return
        bought = 0
        for m in matches:
            slug, team, fair, game = m[0], m[1], m[2], m[3]
            p = current.get(slug)
            if not p:
                continue
            coef = p.get("fee_coef") if p.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
            yes_px, no_px = p["ask"], 1.0 - p["bid"]
            e_yes = fair - yes_px - fee(yes_px, coef)
            e_no = (1.0 - fair) - no_px - fee(no_px, coef)
            side, edge, px = ("YES", e_yes, yes_px) if e_yes >= e_no else ("NO", e_no, no_px)
            if edge < min_edge_c / 100.0 or not (0.10 <= px <= 0.90):
                continue
            if bought >= 4 or self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 37):
                break
            why = "sportsbook odds say %s %.0f%%, Polymarket %s %.0fc (edge %.0fc after fee)" % (
                team, fair * 100, side, px * 100, edge * 100)
            if self.buy(bot, p, side, None, why, t, full_title(slug, p.get("title") or ""), market_url(slug),
                        game_of(slug) if game_of else None):
                bought += 1

    # ---- Revenge Bot --------------------------------------------------------- #
    def revenge_bets(self, matches, info, current, t, full_title, market_url, game_of):
        """matches: [(slug, team, _, game_label, ...)] from the matcher; info: game_label -> revenge dict."""
        bot = "Revenge Bot"
        if bot not in self.enabled:
            return
        bought, done_games = 0, set()
        for m in matches:
            slug, team, game = m[0], m[1], m[3]
            r = info.get(game)
            p = current.get(slug)
            if not r or not p:
                continue
            side = "YES" if team == r["team"] else "NO"     # the market's YES team vs the revenge team
            px = p["ask"] if side == "YES" else 1.0 - p["bid"]
            if not (0.15 <= px <= 0.85):
                self._skip("revenge: price outside 15-85c")
                continue
            if bought >= 3 or self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 37):
                break
            gm = game_of(slug) if game_of else None
            if game in done_games or (gm and self.game_count(bot, gm) >= 1):
                continue   # one revenge bet per game ("Lakers YES" and "Rockets NO" are the same bet)
            why = "%s lost to %s %s on %s: revenge bet on %s" % (
                r["team"], r["beat_by"], r["score"], r["when"], r["team"])
            if self.buy(bot, p, side, None, why, t, full_title(slug, p.get("title") or ""), market_url(slug), gm):
                bought += 1
                done_games.add(game)

    # ---- CFB Dog / CBB Home Value / Injury News / Fade the Public ------------- #
    def pick_bets(self, bot, matches, info, current, t, full_title, market_url, game_of):
        """info: game_label -> {"team", "max_px", "min_px", "why"}: back that team if the price is right."""
        if bot not in self.enabled or not info:
            return
        bought, done = 0, set()
        for m in matches:
            slug, team, label = m[0], m[1], m[3]
            r = info.get(label)
            p = current.get(slug)
            if not r or not p or label in done:
                continue
            side = "YES" if team == r["team"] else "NO"
            px = p["ask"] if side == "YES" else 1.0 - p["bid"]
            if not (r.get("min_px", 0.10) <= px <= r["max_px"]):
                continue
            if bought >= 3 or self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 37):
                break
            gm = game_of(slug) if game_of else None
            if gm and self.game_count(bot, gm) >= 1:
                continue
            why = "%s; Polymarket %s %.0fc" % (r["why"], side, px * 100)
            if self.buy(bot, p, side, None, why, t, full_title(slug, p.get("title") or ""), market_url(slug), gm):
                bought += 1
                done.add(label)

    # ---- Bundle Bot ---------------------------------------------------------- #
    def _cost_for_qty(self, slug, qty, coef):
        """Cost (with fees) to buy exactly qty YES contracts from real sellers, or None."""
        book = self.book(slug)
        if not book:
            return None
        left, cost, fees = qty, 0.0, 0.0
        for px, avail in sorted(book["asks"]):
            if left <= 0:
                break
            if not (0.005 <= px <= 0.99):
                continue
            n = min(left, avail)
            cost += n * (px + fee(px, coef))
            fees += n * fee(px, coef)
            left -= n
        if left > 1e-9:
            return None
        return cost, fees

    def _cost_side(self, slug, qty, side, coef):
        """Cost (with fees) to buy exactly qty contracts of YES or NO from real sellers, or None."""
        book = self.book(slug)
        if not book:
            return None
        levels = book["asks"] if side == "YES" else [(1.0 - px, q) for px, q in book["bids"]]
        left, cost, fees = qty, 0.0, 0.0
        for px, avail in sorted(levels):
            if left <= 1e-9:
                break
            if not (0.005 <= px <= 0.995):
                continue
            n = min(left, avail)
            cost += n * (px + fee(px, coef))
            fees += n * fee(px, coef)
            left -= n
        if left > 1e-9:
            return None
        return cost, fees

    def _open_pair(self, bot, legs, t, why, game=None):
        """legs: [(p, side, qty, cost, fees, title, url)] bought together and held to the result."""
        for p, side, qty, cost, fees_, title, url in legs:
            self._add_cash(bot, -cost)
            self.con.execute(
                "INSERT INTO paper_positions(bot, slug, title, url, game, side, qty, entry_px, entry_fee, cost, "
                "opened_ts, exit_after, why, mark_px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bot, p["slug"], title, url, game, side, qty, (cost - fees_) / qty, fees_, cost, t, None, why,
                 p["bid"] if side == "YES" else 1.0 - p["ask"]))

    # ---- Consistency Checker ------------------------------------------------ #
    def consistency_check(self, current, t, full_title, market_url):
        bot = "Consistency Checker"
        if bot not in self.enabled:
            return
        cfg = self.cfg
        ladders = {}
        for slug, p in current.items():
            title = full_title(slug, p.get("title") or "")
            m = LADDER_RE.search(title)
            if not m or len(LADDER_RE.findall(title)) != 1 or LADDER_FLIP.search(title):
                continue  # one number only, and YES must mean "more"
            try:
                x = float(m.group(2).replace(",", ""))
            except ValueError:
                continue
            key = (title[:m.start(2)] + "#" + title[m.end(2):]).lower().strip() + "|" + (p.get("end") or "")
            ladders.setdefault(key, []).append((x, slug, p, title))
        checked = bought = 0
        for key, rungs in ladders.items():
            if len(rungs) < 2:
                continue
            rungs.sort(key=lambda r: r[0])
            for i in range(len(rungs)):
                for j in range(i + 1, len(rungs)):
                    lo, hi = rungs[i], rungs[j]
                    if lo[0] == hi[0]:
                        continue
                    # YES on the lower line + NO on the higher line: at least one always wins
                    if hi[2]["bid"] <= lo[2]["ask"]:
                        continue  # prices agree with logic: nothing to do
                    if checked >= cfg.get("consistency_books_per_scan", 12) or bought >= 2:
                        return
                    checked += 1
                    self._skip("consistency: contradiction checked")
                    if self.con.execute("SELECT 1 FROM paper_positions WHERE bot=? AND status='open' AND slug IN (?,?)",
                                        (bot, lo[1], hi[1])).fetchone():
                        continue
                    budget = min(float(cfg.get("paper_stake", 25)), self.cash(bot))
                    guess = lo[2]["ask"] + (1.0 - hi[2]["bid"])
                    if budget <= 0 or guess <= 0:
                        return
                    qty = math.floor(budget / guess * 100) / 100.0
                    if qty < 1:
                        continue
                    c_lo = lo[2].get("fee_coef") if lo[2].get("fee_coef") is not None else cfg.get("fee_coefficient", 0.07)
                    c_hi = hi[2].get("fee_coef") if hi[2].get("fee_coef") is not None else cfg.get("fee_coefficient", 0.07)
                    a = self._cost_side(lo[1], qty, "YES", c_lo)
                    b = self._cost_side(hi[1], qty, "NO", c_hi)
                    if a is None or b is None:
                        self._skip("consistency: not enough for sale")
                        continue
                    total = a[0] + b[0]
                    if total > qty * cfg.get("consistency_max_cost", 0.97) or total > self.cash(bot):
                        self._skip("consistency: real cost too high")
                        continue
                    why = "logic gap: YES at %g + NO at %g cost %.0fc per $1 (one always pays)" % (
                        lo[0], hi[0], 100 * total / qty)
                    self._open_pair(bot, [(lo[2], "YES", qty, a[0], a[1], lo[3], market_url(lo[1])),
                                          (hi[2], "NO", qty, b[0], b[1], hi[3], market_url(hi[1]))], t, why)
                    log.info("PAPER Consistency Checker: %s | %s", lo[3][:60], why)
                    bought += 1

    # ---- Deadline Decay ------------------------------------------------------ #
    def deadline_decay(self, current, t, full_title, market_url):
        bot = "Deadline Decay"
        if bot not in self.enabled:
            return
        cfg = self.cfg
        picks = []
        for slug, p in current.items():
            if (p.get("category") or "").lower() == "sports" or not (0.03 <= p["bid"] <= 0.15):
                continue
            end = parse_ts(p.get("end"))
            if not end or not (t + 86400 <= end <= t + cfg.get("deadline_max_days", 14) * 86400):
                continue
            title = full_title(slug, p.get("title") or "")
            if not DEADLINE_RE.search(title) or NOT_DEADLINE.search(title) or COIN_FLIP_WORDS.search(title):
                continue
            if self.holds(bot, slug):
                continue
            picks.append((slug, p, title))
        if not picks:
            self._skip("deadline: none found right now")
            return
        random.shuffle(picks)
        bought = 0
        for slug, p, title in picks[:cfg.get("deadline_books_per_scan", 8)]:
            if bought >= 3 or self.open_count(bot) >= cfg.get("paper_max_open_per_bot", 15):
                break
            self._skip("deadline: candidates checked")
            if self.buy(bot, p, "NO", None, "'%s' priced %.0fc with days left: betting it doesn't happen" % (
                    title[:60], p["bid"] * 100), t, title, market_url(slug), None):
                bought += 1

    def bundle_check(self, event_name, legs, t, market_url):
        """legs: parsed markets for every outcome of one event (exactly one should win)."""
        bot = "Bundle Bot"
        if bot not in self.enabled or len(legs) < 2:
            return False
        if self.con.execute("SELECT 1 FROM paper_positions WHERE bot=? AND status='open' AND why LIKE ?",
                            (bot, "bundle: " + event_name + " %")).fetchone():
            return False
        ends = [parse_ts(l.get("end")) for l in legs]
        if not all(ends) or max(ends) > t + self.cfg.get("bundle_max_days", 21) * 86400:
            self._skip("bundle: ends too far away")
            return False
        open_legs = self.con.execute("SELECT COUNT(*) FROM paper_positions WHERE bot=? AND status='open'",
                                     (bot,)).fetchone()[0]
        if open_legs + len(legs) > self.cfg.get("bundle_max_open_legs", 80):
            return False
        guess = sum(l["ask"] for l in legs)
        budget = min(float(self.cfg.get("paper_stake", 25)), self.cash(bot))
        if guess <= 0 or budget <= 0:
            return False
        qty = math.floor(budget / guess * 100) / 100.0
        if qty < 1:
            return False
        fills = []
        for l in legs:
            coef = l.get("fee_coef") if l.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
            got = self._cost_for_qty(l["slug"], qty, coef)
            if got is None:
                self._skip("bundle: not enough for sale on every outcome")
                return False
            fills.append(got)
        total = sum(c for c, f in fills)
        if total > qty * self.cfg.get("bundle_max_cost", 0.97) or total > self.cash(bot):
            self._skip("bundle: real cost too high")
            return False
        n = len(legs)
        for i, (l, (cost, fees_)) in enumerate(zip(legs, fills)):
            self._add_cash(bot, -cost)
            self.con.execute(
                "INSERT INTO paper_positions(bot, slug, title, url, game, side, qty, entry_px, entry_fee, cost, "
                "opened_ts, exit_after, why, mark_px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (bot, l["slug"], event_name + " - " + (l.get("title") or l["slug"]), market_url(l["slug"]), None,
                 "YES", qty, (cost - fees_) / qty, fees_, cost, t, None,
                 "bundle: %s (%d of %d, all cost %.0fc per $1)" % (event_name, i + 1, n, 100 * total / qty),
                 l["bid"]))
        log.info("PAPER Bundle Bot bought all %d outcomes of %s for %.1fc per $1", n, event_name[:60],
                 100 * total / qty)
        return True

    # ---- Whale Follower ------------------------------------------------------ #
    def whale_watch(self, current, t, full_title, market_url, game_of):
        bot = "Whale Follower"
        if bot not in self.enabled:
            return
        cfg = self.cfg
        if not hasattr(self, "_whales"):
            self._whales = {}      # slug -> (time, traded, mid, busy)
            self._whale_rotated = 0.0
            try:   # pick up where we left off before a restart
                row = self.con.execute("SELECT v FROM status WHERE k='whale_state'").fetchone()
                if row and row[0]:
                    saved = json.loads(row[0])
                    if t - saved.get("ts", 0) < 1800:   # only if it's recent enough to still mean something
                        self._whales = {k: (tuple(v) if v else None) for k, v in saved.get("w", {}).items()}
                        self._whale_rotated = saved.get("r", 0.0)
            except Exception:
                pass
        size = cfg.get("whale_watch_size", 40)
        # Drop markets that are gone, then every hour swap out the 10 quietest for new ones
        for slug in [s for s in self._whales if s not in current]:
            self._whales.pop(slug, None)
        if t - self._whale_rotated > 3600 and len(self._whales) >= size:
            self._whale_rotated = t
            quiet = sorted(self._whales, key=lambda s: self._whales[s][3] if len(self._whales[s]) > 3 else 0)[:10]
            for s in quiet:
                self._whales.pop(s, None)
        if len(self._whales) < size:
            pool = []
            for slug, p in current.items():
                if slug in self._whales or not (0.10 <= p.get("mid", 0) <= 0.90):
                    continue
                title = full_title(slug, p.get("title") or "")
                if self._pickable(p, t, title, 2, 7):
                    pool.append(slug)
            random.shuffle(pool)
            for slug in pool[:size - len(self._whales)]:
                self._whales[slug] = None
        big = cfg.get("whale_min_contracts", 500)
        for slug in list(self._whales):
            p = current.get(slug)
            book = self.book(slug)
            if not p or not book:
                continue
            traded = book.get("traded") or 0.0
            prev = self._whales.get(slug)
            busy = (prev[3] if prev and len(prev) > 3 else 0.0)
            if prev and prev[1] is not None:
                burst = traded - prev[1]
                busy = 0.8 * busy + max(0.0, burst)
                move = p["mid"] - prev[2]
                if burst >= big and abs(move) >= cfg.get("whale_min_move_cents", 2) / 100.0:
                    side = "YES" if move > 0 else "NO"
                    title = full_title(slug, p.get("title") or "")
                    if not self.is_live(p, title, t) and self.open_count(bot) < cfg.get("paper_max_open_per_bot", 15):
                        self.buy(bot, p, side, None, "%.0f contracts traded in one scan, price %+.0fc: following" % (
                            burst, move * 100), t, title, market_url(slug), game_of(slug) if game_of else None)
            self._whales[slug] = (t, traded, p["mid"], busy)
        try:   # remember the watch list across restarts
            self.con.execute("INSERT OR REPLACE INTO status(k, v) VALUES ('whale_state', ?)", (json.dumps(
                {"ts": t, "r": self._whale_rotated, "w": {k: (list(v) if v else None) for k, v in self._whales.items()}}),))
        except Exception:
            pass

    # ---- Longshot Fader ---------------------------------------------------- #
    def _pickable(self, p, t, title, min_h, max_days):
        """Sports, not live, not a coin flip, ending in the window."""
        if (p.get("category") or "").lower() != "sports":
            return False
        end = parse_ts(p.get("end"))
        if not end or not (t + min_h * 3600 < end <= t + max_days * 86400):
            return False
        if COIN_FLIP_WORDS.search(title) or self.is_live(p, title, t):
            return False
        return True

    def _longshots(self, current, t, full_title, market_url, game_of):
        cfg = self.cfg
        lo, hi = cfg.get("longshot_min_cents", 2) / 100.0, cfg.get("longshot_max_cents", 10) / 100.0
        picks = []
        for slug, p in current.items():
            if not (lo <= p["bid"] <= hi):
                continue  # the underdog's YES must be 2-10c, so NO costs 90-98c (real book checked when buying)
            title = full_title(slug, p.get("title") or "")
            if self._pickable(p, t, title, 12, cfg.get("longshot_max_days", 7)) and not self.holds("Longshot Fader", slug):
                picks.append((slug, p, title))
        random.shuffle(picks)
        bought = 0
        if not picks:
            self._skip("longshot: no underdogs at 2-10c right now")
        for slug, p, title in picks[:cfg.get("longshot_books_per_scan", 8)]:
            self._skip("longshot: underdogs checked")
            if bought >= 3 or self.open_count("Longshot Fader") >= cfg.get("paper_max_open_per_bot", 15):
                break
            if self.buy("Longshot Fader", p, "NO", None,
                        "underdog priced %.0fc: betting against it" % (p["bid"] * 100), t,
                        title, market_url(slug), game_of(slug) if game_of else None):
                bought += 1

    # ---- Store Bot ---------------------------------------------------------- #
    def _store_counts(self, slug=None, game=None):
        q = "SELECT COUNT(*) FROM paper_orders WHERE bot='Store Bot'"
        if slug:
            return self.con.execute(q + " AND slug=?", (slug,)).fetchone()[0]
        if game:
            return self.con.execute(q + " AND game=?", (game,)).fetchone()[0]
        return self.con.execute(q).fetchone()[0]

    def _store_new_offers(self, current, t, full_title, market_url, game_of):
        cfg = self.cfg
        bot = "Store Bot"
        busy = self.open_count(bot) + self._store_counts()
        if busy >= cfg.get("store_max_open", 10):
            return
        real_q = cfg.get("store_real_qty", 5)
        picks = []
        for slug, p in current.items():
            if not (0.15 <= p.get("mid", 0) <= 0.85):
                continue
            title = full_title(slug, p.get("title") or "")
            if not self._pickable(p, t, title, 12, cfg.get("store_max_days", 7)):
                continue
            if self.holds(bot, slug) or self._store_counts(slug=slug):
                continue
            if self.con.execute("SELECT 1 FROM paper_positions WHERE bot=? AND slug=? AND closed_ts>?",
                                (bot, slug, t - cfg.get("store_cooldown_minutes", 120) * 60)).fetchone():
                continue  # just traded here: don't jump straight back into a falling market
            picks.append((slug, p, title))
        random.shuffle(picks)
        placed = 0
        for slug, p, title in picks[:cfg.get("store_books_per_scan", 8)]:
            if placed >= 2 or busy + placed >= cfg.get("store_max_open", 10):
                break
            game = game_of(slug) if game_of else None
            if game and self.game_count(bot, game) + self._store_counts(game=game) >= cfg.get("paper_max_per_game", 2):
                continue
            book = self.book(slug)
            if not book:
                continue
            if book.get("traded", 0) < cfg.get("store_min_traded", 100):
                self._skip("store: too quiet")
                continue
            bid = self.real_best(book, "bids", real_q)
            ask = self.real_best(book, "asks", real_q)
            if bid is None or ask is None:
                continue
            if (ask - bid) * 100 < cfg.get("store_min_gap_cents", 3) - 0.01:
                self._skip("store: gap too small")
                continue
            px = round(bid + 0.01, 2)
            sell = round(px + cfg.get("store_target_cents", 2) / 100.0, 2)
            stake = min(float(cfg.get("paper_stake", 25)), self.cash(bot))
            qty = math.floor(stake / px * 100) / 100.0
            if qty <= 0 or sell > ask + 1e-9:
                continue
            self.con.execute(
                "INSERT INTO paper_orders(bot, slug, title, url, game, side, px, qty, sell_px, placed_ts) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", (bot, slug, title, market_url(slug), game, "YES", px, qty, sell, t))
            log.info("PAPER Store Bot offers to buy %.2f YES @ %.2f  %s", qty, px, title[:60])
            placed += 1

    def _store_orders(self, current, t):
        """Check waiting buy offers: did a seller take it, or should we give up?"""
        cfg = self.cfg
        bot = "Store Bot"
        real_q = cfg.get("store_real_qty", 5)
        for o in [dict(r) for r in self.con.execute("SELECT * FROM paper_orders WHERE bot=?", (bot,))]:
            p = current.get(o["slug"])
            why = None
            if p is None:
                why = "market gone"
            elif t - o["placed_ts"] > cfg.get("store_order_minutes", 30) * 60:
                why = "nobody took the offer"
            book = None if why else self.book(o["slug"])
            if not why and book:
                ask = self.real_best(book, "asks", real_q)
                bid = self.real_best(book, "bids", real_q)
                if ask is not None and ask <= o["px"] + 1e-9:
                    # A real seller is now willing to sell at our price or lower:
                    # they would have sold to us. Count it as filled at OUR price.
                    cost = o["qty"] * o["px"] * (1 + 0)   # no fee on a waiting (maker) offer
                    if self.cash(bot) >= cost:
                        self._add_cash(bot, -cost)
                        self.con.execute(
                            "INSERT INTO paper_positions(bot, slug, title, url, game, side, qty, entry_px, "
                            "entry_fee, cost, opened_ts, exit_after, why, mark_px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (bot, o["slug"], o["title"], o["url"], o["game"], "YES", o["qty"], o["px"], 0.0, cost, t,
                             t + cfg.get("store_hold_minutes", 120) * 60,
                             "offered %.0fc, a seller took it; asking %.0fc|sell=%.4f" % (
                                 o["px"] * 100, o["sell_px"] * 100, o["sell_px"]), o["px"]))
                        log.info("PAPER Store Bot filled %.2f YES @ %.2f  %s", o["qty"], o["px"], o["title"][:60])
                    why = "filled"
                elif bid is not None and bid > o["px"] + 0.01 + 1e-9:
                    why = "price ran away"
            if why:
                self.con.execute("DELETE FROM paper_orders WHERE id=?", (o["id"],))
                if why != "filled":
                    self._skip("store: offer cancelled (%s)" % why)

    def _store_exit(self, pos, sell_px, t):
        """Sell offer for a filled Store Bot bet. Returns 'sold', a taker-exit reason, or None."""
        cfg = self.cfg
        target = float(pos["why"].split("|sell=")[1]) if "|sell=" in (pos["why"] or "") else None
        book = self.book(pos["slug"])
        if target is not None and book:
            bid = self.real_best(book, "bids", max(cfg.get("store_real_qty", 5), 0))
            if bid is not None and bid >= target - 1e-9:
                # A real buyer now pays our asking price or more: they would have bought ours
                self._close(pos, target, 0.0, "sold at our price (no fee)", t)
                return "sold"
        if (sell_px - pos["entry_px"]) * 100 <= -cfg.get("store_stop_cents", 4):
            return "hit stop loss"
        return None

    def waiting_offers(self):
        return [dict(r) for r in self.con.execute("SELECT * FROM paper_orders ORDER BY placed_ts DESC")]

    def equity(self):
        cash = self.cash()  # all bots together
        held = self.con.execute(
            "SELECT COALESCE(SUM(qty * mark_px), 0) FROM paper_positions WHERE status='open'").fetchone()[0]
        return cash + held, cash
