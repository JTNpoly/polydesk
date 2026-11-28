"""
Pretend wallet + bots for Poly Desk.

Every bot trades FAKE money from one shared wallet (starts at $1,500) at REAL
Polymarket US prices: it buys at the ask, sells at the bid, and pays taker fees.
Nothing here ever touches a real account.

Each bot has a "job card": a simple rule saying when to buy and when to sell.
"""

import logging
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
CREATE TABLE IF NOT EXISTS paper_equity (ts REAL PRIMARY KEY, equity REAL, cash REAL);
"""

BOTS = {
    "Momentum": "A price jumped 10c+ and the toll is cheap: bet it keeps going. Sells after 1 hour.",
    "Snapback": "Same jump: bet it bounces back. Sells after 1 hour.",
    "Copycat": "Kalshi or main Polymarket prices it 5c+ differently: bet Polymarket US catches up. "
               "Sells when the gap closes or after 1 day.",
    "Favorites": "Priced 85-95c and ends within 3 days: buy the likely winner. Holds until the market ends.",
}


def fee(price, coef):
    return coef * price * (1.0 - price)


def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class PaperDesk:
    def __init__(self, con, cfg):
        self.con = con
        self.cfg = cfg
        v = None
        try:
            v = con.execute("SELECT v FROM paper_wallet WHERE k='version'").fetchone()
        except Exception:
            pass
        if not v or v[0] < 2:
            # Version 2: every bot gets its own wallet. Start the practice over cleanly.
            con.executescript("DROP TABLE IF EXISTS paper_wallet; DROP TABLE IF EXISTS paper_positions; "
                              "DROP TABLE IF EXISTS paper_equity;")
        con.executescript(PAPER_SCHEMA)
        if not con.execute("SELECT 1 FROM paper_wallet WHERE k='version'").fetchone():
            total = float(cfg.get("paper_start_cash", 1500))
            each = total / len(BOTS)
            con.execute("INSERT INTO paper_wallet VALUES ('version', 2)")
            con.execute("INSERT INTO paper_wallet VALUES ('start', ?)", (total,))
            for bot in BOTS:
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("cash:" + bot, each))
                con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("start:" + bot, each))
            con.commit()
        self.last_equity = 0.0
        self.enabled = set(cfg.get("paper_bots", list(BOTS)))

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
    def buy(self, bot, p, side, hold_seconds, why, t, title=None, url=None, game=None):
        """Buy YES or NO on market p with the standard stake. Returns True if bought."""
        if bot not in self.enabled:
            return False
        if self.holds(bot, p["slug"]) or self.open_count(bot) >= self.cfg.get("paper_max_open_per_bot", 15):
            return False
        if self.game_count(bot, game) >= self.cfg.get("paper_max_per_game", 2):
            return False  # spread bets out: one game can't sink a bot
        price = p["ask"] if side == "YES" else 1.0 - p["bid"]
        if not (0.02 <= price <= 0.98):
            return False
        coef = p.get("fee_coef") if p.get("fee_coef") is not None else self.cfg.get("fee_coefficient", 0.07)
        per = price + fee(price, coef)
        qty = int(self.cfg.get("paper_stake", 25) // per)
        if qty < 1:
            return False
        cost = qty * per
        if cost > self.cash(bot):
            return False
        self._add_cash(bot, -cost)
        self.con.execute(
            "INSERT INTO paper_positions(bot, slug, title, url, game, side, qty, entry_px, entry_fee, cost, "
            "opened_ts, exit_after, why, mark_px) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (bot, p["slug"], title or p["title"], url, game, side, qty, price, qty * fee(price, coef),
             cost, t, (t + hold_seconds) if hold_seconds else None, why, self._mark(p, side)))
        log.info("PAPER %s bought %d %s @ %.2f  %s", bot, qty, side, price, (title or p["title"])[:60])
        return True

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
    def on_signal(self, kind, tag, direction, p, t, title, url, gap_target=None, game=None):
        if direction == 0:
            return
        follow = "YES" if direction > 0 else "NO"
        fade = "NO" if direction > 0 else "YES"
        if kind == "line move" and tag.startswith("big move, cheap toll"):
            self.buy("Momentum", p, follow, 3600, "big jump, betting it keeps going", t, title, url, game)
            self.buy("Snapback", p, fade, 3600, "big jump, betting it bounces back", t, title, url, game)
        elif kind.startswith("gap vs") and (p["ask"] - p["bid"]) <= 0.0301:
            why = "%s: %s" % (kind, tag)
            if gap_target is not None:
                why += " (their price %.0fc)|target=%.4f" % (gap_target * 100, gap_target)
            self.buy("Copycat", p, follow, 86400, why, t, title, url, game)

    # ---- every scan --------------------------------------------------------- #
    def update(self, current, t, full_title, market_url, settles, game_of=None):
        """current: slug -> market; settles: slug -> final price for finished markets."""
        positions = [dict(r) for r in self.con.execute(
            "SELECT * FROM paper_positions WHERE status='open'")]
        for pos in positions:
            p = current.get(pos["slug"])
            coef = self.cfg.get("fee_coefficient", 0.07)
            if p is None:
                s = settles.get(pos["slug"])
                if s is not None:  # market finished: paid $1 per winning contract, $0 otherwise
                    px = s if pos["side"] == "YES" else 1.0 - s
                    self._close(pos, px, 0.0, "market ended", t)
                continue
            if p.get("fee_coef") is not None:
                coef = p["fee_coef"]
            mark = self._mark(p, pos["side"])
            self.con.execute("UPDATE paper_positions SET mark_px=? WHERE id=?", (mark, pos["id"]))
            reason = None
            if pos["exit_after"] and t >= pos["exit_after"]:
                reason = "time is up"
            elif pos["bot"] == "Copycat" and "|target=" in (pos["why"] or ""):
                target = float(pos["why"].split("|target=")[1])
                if abs(p["mid"] - target) <= 0.01:
                    reason = "gap closed"
            if reason and mark > 0:
                self._close(pos, mark, pos["qty"] * fee(mark, coef), reason, t)

        # Favorites bot looks for likely winners ending soon
        if "Favorites" in self.enabled:
            bought = 0
            soon = t + 3 * 86400
            for slug, p in current.items():
                if bought >= 3 or self.open_count("Favorites") >= self.cfg.get("paper_max_open_per_bot", 15):
                    break
                end = parse_ts(p.get("end"))
                if not end or not (t < end <= soon):
                    continue
                if 0.85 <= p["ask"] <= 0.95 and (p["ask"] - p["bid"]) <= 0.0201:
                    if self.buy("Favorites", p, "YES", None, "priced %.0fc, ends soon" % (p["ask"] * 100), t,
                                full_title(slug, p["title"]), market_url(slug),
                                game_of(slug) if game_of else None):
                        bought += 1

        # Equity snapshot every 5 minutes, for the chart
        if t - self.last_equity >= 300:
            self.last_equity = t
            eq, cash = self.equity()
            self.con.execute("INSERT OR REPLACE INTO paper_equity VALUES (?,?,?)", (t, eq, cash))

    def equity(self):
        cash = self.cash()  # all bots together
        held = self.con.execute(
            "SELECT COALESCE(SUM(qty * mark_px), 0) FROM paper_positions WHERE status='open'").fetchone()[0]
        return cash + held, cash
