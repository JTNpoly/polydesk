"""
Shadow lab: test bots that bet FAKE money only, in their own database (shadow.db), hidden from the main
Dashboard and never copied with real money. They are variations of the Rise Holder trigger (sports price
jumped 5c+ before the game, hold to the result) so we can find WHERE its edge is, plus one 'opposite' test.

Grading for every bot (main and shadow) lives in grade.py.
"""
import json
import logging
import re
import sqlite3
import time

import paper
import tags

log = logging.getLogger("polydesk")

def _market_kind(title):
    t = (title or "").lower()
    if "record at least" in t:
        return "prop"
    if " cover " in t or "spread" in t:
        return "spread"
    if "total in" in t or "more than" in t and " in " in t:
        return "total"
    if "who will win" in t or " beat " in t or " defeat " in t:
        return "winner"
    return "other"


# Each test bot: (name, follow or fade, rule). f has: sport, move (cents), price (paid), kind, hrs (to start or None)
_SPORTS = ("NBA", "College", "NHL", "NFL", "Tennis", "Soccer")
VARIANTS = []
for sp in _SPORTS:
    VARIANTS.append(("Lab: Rise %s only" % sp, "follow", lambda f, sp=sp: f["sport"] == sp))
    VARIANTS.append(("Lab: Rise %s big jumps (8c+)" % sp, "follow", lambda f, sp=sp: f["sport"] == sp and f["move"] >= 8))
    VARIANTS.append(("Lab: Fade %s big jumps (8c+)" % sp, "fade", lambda f, sp=sp: f["sport"] == sp and f["move"] >= 8))
for kd, nm in (("winner", "winner bets"), ("spread", "spreads"), ("total", "totals"), ("prop", "player props")):
    VARIANTS.append(("Lab: Rise %s" % nm, "follow", lambda f, kd=kd: f["kind"] == kd))
    VARIANTS.append(("Lab: Fade %s" % nm, "fade", lambda f, kd=kd: f["kind"] == kd))
VARIANTS += [
    ("Lab: Rise small jumps (5-7c)", "follow", lambda f: f["move"] < 8),
    ("Lab: Rise big jumps (8c+)", "follow", lambda f: f["move"] >= 8),
    ("Lab: Rise huge jumps (12c+)", "follow", lambda f: f["move"] >= 12),
    ("Lab: Fade big jumps (8c+)", "fade", lambda f: f["move"] >= 8),
    ("Lab: Fade huge jumps (12c+)", "fade", lambda f: f["move"] >= 12),
    ("Lab: Rise coin flips (35-65c)", "follow", lambda f: 0.35 <= f["price"] <= 0.65),
    ("Lab: Rise favorites (65c+)", "follow", lambda f: f["price"] >= 0.65),
    ("Lab: Rise big favorites (80c+)", "follow", lambda f: f["price"] >= 0.80),
    ("Lab: Rise underdogs (under 35c)", "follow", lambda f: f["price"] < 0.35),
    ("Lab: Fade to the underdog (pay under 35c)", "fade", lambda f: f["price"] < 0.35),
    ("Lab: Fade to the favorite (pay 65c+)", "fade", lambda f: f["price"] >= 0.65),
    ("Lab: Rise close to game (<12h)", "follow", lambda f: f["hrs"] is not None and f["hrs"] < 12),
    ("Lab: Rise last 3 hours", "follow", lambda f: f["hrs"] is not None and f["hrs"] < 3),
    ("Lab: Rise early (>24h)", "follow", lambda f: f["hrs"] is not None and f["hrs"] > 24),
    ("Lab: Rise NBA spreads", "follow", lambda f: f["sport"] == "NBA" and f["kind"] == "spread"),
    ("Lab: Rise NBA props", "follow", lambda f: f["sport"] == "NBA" and f["kind"] == "prop"),
    ("Lab: Rise college winners", "follow", lambda f: f["sport"] == "College" and f["kind"] == "winner"),
    ("Lab: Rise NBA coin flips", "follow", lambda f: f["sport"] == "NBA" and 0.35 <= f["price"] <= 0.65),
    # Dec 29 clones of the winners: same idea, slightly different rule, to find the strongest version
    ("Lab: Fade NBA jumps (6c+)", "fade", lambda f: f["sport"] == "NBA" and f["move"] >= 6),
    ("Lab: Fade NBA huge jumps (12c+)", "fade", lambda f: f["sport"] == "NBA" and f["move"] >= 12),
    ("Lab: Fade NBA big jumps, last 12h", "fade",
     lambda f: f["sport"] == "NBA" and f["move"] >= 8 and f["hrs"] is not None and f["hrs"] < 12),
    ("Lab: Fade NBA big jumps, winner bets", "fade",
     lambda f: f["sport"] == "NBA" and f["move"] >= 8 and f["kind"] == "winner"),
    ("Lab: Rise totals NBA", "follow", lambda f: f["kind"] == "total" and f["sport"] == "NBA"),
    ("Lab: Rise totals College", "follow", lambda f: f["kind"] == "total" and f["sport"] == "College"),
    ("Lab: Rise totals big jumps (8c+)", "follow", lambda f: f["kind"] == "total" and f["move"] >= 8),
]
# Live-game test bots: same 5c+ jump trigger, but DURING the game (prices swing a lot more).
# f["kind"], f["sport"], f["move"], f["price"] as above.
LIVE_VARIANTS = [
    ("Lab: LIVE Rise any game", "follow", lambda f: True),
    ("Lab: LIVE Fade any game", "fade", lambda f: True),
    ("Lab: LIVE Fade big swings (10c+)", "fade", lambda f: f["move"] >= 10),
    ("Lab: LIVE Fade huge swings (15c+)", "fade", lambda f: f["move"] >= 15),
    ("Lab: LIVE Rise favorites (65c+)", "follow", lambda f: f["price"] >= 0.65),
    ("Lab: LIVE Fade to the underdog (pay under 35c)", "fade", lambda f: f["price"] < 0.35),
    ("Lab: LIVE Rise winner bets", "follow", lambda f: f["kind"] == "winner"),
    ("Lab: LIVE Fade winner bets", "fade", lambda f: f["kind"] == "winner"),
    ("Lab: LIVE Rise NBA", "follow", lambda f: f["sport"] == "NBA"),
    ("Lab: LIVE Fade NBA", "fade", lambda f: f["sport"] == "NBA"),
    ("Lab: LIVE Rise NFL", "follow", lambda f: f["sport"] == "NFL"),
    ("Lab: LIVE Fade NFL", "fade", lambda f: f["sport"] == "NFL"),
    ("Lab: LIVE Rise College", "follow", lambda f: f["sport"] == "College"),
    ("Lab: LIVE Fade College", "fade", lambda f: f["sport"] == "College"),
    ("Lab: LIVE Rise Soccer", "follow", lambda f: f["sport"] == "Soccer"),
    ("Lab: LIVE Fade Soccer", "fade", lambda f: f["sport"] == "Soccer"),
]
VETO_BOT = "Lab: Rise + books veto"
AGREE_BOT = "Lab: Rise + books agree"            # only when the sportsbooks say it's UNDER-priced (1c+)
SIZED_RISE_BOT = "Lab: Rise, bet more when sure"   # big stake if books say 3c+ cheap, small stake otherwise
SIZED_GAP_BOT = "Lab: Books Gap, bet more when sure"
BIG_STAKE, SMALL_STAKE = 50.0, 15.0              # fake dollars (normal test bet is $25)
MAX_REAL_GAP = 0.12     # a "gap" bigger than 12c is almost always a matching mistake, not a gift: skip it
COLLEGE_CLONES = [      # (name, smallest gap, lowest price, highest price, only within N hours or None)
    ("Lab: Books Gap College (5c)", 0.05, 0.05, 0.90, None),
    ("Lab: Books Gap College underdogs (3c)", 0.03, 0.05, 0.45, None),
    ("Lab: Books Gap College favorites (3c)", 0.03, 0.55, 0.90, None),
    ("Lab: Books Gap College last 6 hours (3c)", 0.03, 0.05, 0.90, 6),
]
# Books Gap: before a game, buy when Polymarket is cheaper than DraftKings + FanDuel's fair price (vig removed)
GAP_BOTS = [("Lab: Books Gap 3c", 0.03), ("Lab: Books Gap 5c", 0.05), ("Lab: Books Gap 8c", 0.08)]
GAP_SPORTS = ["NBA", "College", "NFL", "NHL", "Soccer", "Tennis", "Other"]   # Books Gap 3c, split by sport
GAP_PRICE_BOTS = [("Lab: Books Gap underdogs (3c)", 0.05, 0.45), ("Lab: Books Gap favorites (3c)", 0.55, 0.90)]
GAP_SPORT_BOTS = {sp: "Lab: Books Gap %s (3c)" % sp for sp in GAP_SPORTS}
LAST_HOUR_BOT = "Lab: Books Gap last hour (3c)"
MOVED_BOT = "Lab: Books Moved"
# Checking the Edge Finder's too-good-to-be-true underdog rules with real order books (before games only)
DOG_BOTS = [("Lab: Underdog Tennis 10-25c", "Tennis", 0.10, 0.25), ("Lab: Underdog any sport 2-10c", None, 0.02, 0.10),
            ("Lab: Underdog NBA 2-10c", "NBA", 0.02, 0.10)]
# Hidden test bots that earned a spot on the Home page (fake money): test name -> Home bot name
PROMOTED = {"Lab: LIVE Rise Soccer": "LIVE Rise Soccer", "Lab: LIVE Fade NBA": "LIVE Fade NBA"}
LAB_BOTS = {name: "Hidden test bot (fake money): %s." % name[5:] for name, _, _ in VARIANTS + LIVE_VARIANTS}
LAB_BOTS[AGREE_BOT] = ("Hidden test bot (fake money): Rise Holder, but ONLY bets when DraftKings + FanDuel say "
                       "Polymarket's price is at least 1c too cheap.")
LAB_BOTS[SIZED_RISE_BOT] = ("Hidden test bot (fake money): Rise Holder that bets $50 when the sportsbooks say it's 3c+ "
                            "too cheap, $15 otherwise, and skips it when they say it's 2c+ too expensive.")
LAB_BOTS[SIZED_GAP_BOT] = ("Hidden test bot (fake money): Books Gap that bets $50 on gaps of 8c or more and $15 on "
                           "gaps of 3-7c.")
for _n, _g, _lo, _hi, _h in COLLEGE_CLONES:
    LAB_BOTS[_n] = "Hidden test bot (fake money): copy of Books Gap College with one rule changed: %s." % _n.split("College ", 1)[1]
LAB_BOTS[VETO_BOT] = "Hidden test bot (fake money): Rise Holder, but skips bets the sportsbooks say are 2c+ overpriced."
for _sp, _n in GAP_SPORT_BOTS.items():
    LAB_BOTS[_n] = "Hidden test bot (fake money): Books Gap 3c, %s games only." % _sp
for _n, _lo, _hi in GAP_PRICE_BOTS:
    LAB_BOTS[_n] = "Hidden test bot (fake money): Books Gap 3c, only teams priced %.0f-%.0fc." % (_lo * 100, _hi * 100)
LAB_BOTS[LAST_HOUR_BOT] = ("Hidden test bot (fake money): Books Gap 3c, but only in the last hour before a game "
                           "(when sportsbook prices are sharpest).")
for _n, _sp, _lo, _hi in DOG_BOTS:
    LAB_BOTS[_n] = ("Hidden test bot (fake money): checks an Edge Finder rule for real. Before a game, buys the "
                    "underdog %sat %.0f-%.0fc if real sellers are there. Holds to the result." % (
                        (_sp + " ") if _sp else "", _lo * 100, _hi * 100))
LAB_BOTS[MOVED_BOT] = ("Hidden test bot (fake money): DraftKings/FanDuel just raised a team's chance 3c+ and "
                       "Polymarket hasn't caught up (2c+ cheaper than the new fair price): buy before it does.")
for _n, _g in GAP_BOTS:
    LAB_BOTS[_n] = ("Hidden test bot (fake money): before a game, buys a team when Polymarket is %.0fc+ cheaper than "
                    "DraftKings + FanDuel's fair price. Holds to the result." % (_g * 100))
SHADOW_DB = "shadow.db"


class Shadow:
    def __init__(self, cfg, main_db_path, book_fn):
        self.main = None          # the Home page desk, set by lab.py (for promoted bots)
        self.cfg = cfg
        path = main_db_path.replace("lab.db", SHADOW_DB) if main_db_path.endswith("lab.db") else \
            main_db_path + ".shadow"
        self.path = path
        self.con = sqlite3.connect(path, timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(paper.PAPER_SCHEMA)
        self.con.execute("CREATE TABLE IF NOT EXISTS status (k TEXT PRIMARY KEY, v TEXT)")
        self.con.commit()
        # the real market list lives in the main database: read it from there
        self.con.execute("ATTACH DATABASE ? AS core", (main_db_path,))
        scfg = dict(cfg)
        scfg["paper_bots"] = list(LAB_BOTS)
        self.desk = paper.PaperDesk(self.con, scfg)
        self.desk.book_fn = book_fn
        self.desk.enabled = set(LAB_BOTS)
        each = float(cfg.get("paper_bot_money", 375))
        for bot in LAB_BOTS:
            if not self.con.execute("SELECT 1 FROM paper_wallet WHERE k=?", ("cash:" + bot,)).fetchone():
                self.con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("cash:" + bot, each))
                self.con.execute("INSERT INTO paper_wallet VALUES (?, ?)", ("start:" + bot, each))
        self.con.commit()

    def on_signal(self, kind, tag, direction, p, t, title, url, game, move_c):
        """Same trigger as Rise Holder, then each test bot's own filter."""
        try:
            if direction == 0 or kind != "line move" or tag.startswith("jumped to 50c"):
                return
            if (p.get("category") or "").lower() != "sports" or abs(move_c) < 5:
                return
            end = paper.parse_ts(p.get("end"))
            live = self.desk.is_live(p, title, t)
            if live and not self.cfg.get("lab_live_bots", False):
                return            # Dec 29: every in-game test bot lost its whole fake wallet, so they're off
            if (p["ask"] - p["bid"]) * 100 > (2.01 if live else 1.01):
                return
            if paper.COIN_FLIP_WORDS.search(title or "") or p.get("tt") or not paper.one_game(title):
                return
            start = paper.parse_ts(p.get("game_start"))
            if not live:
                if end and end - t < 12 * 3600:
                    return
                finish = start or end
                if not finish or finish > t + 3 * 86400:
                    return
            follow = "YES" if direction > 0 else "NO"
            fade = "NO" if direction > 0 else "YES"
            sport = (tags.tag_of(title or "", p.get("slug") or "") or ("Other",))[0]
            base = {"sport": sport, "move": abs(move_c), "kind": _market_kind(title),
                    "hrs": (start - t) / 3600 if start and not live else None}
            for name, how, rule in (LIVE_VARIANTS if live else VARIANTS):
                side = follow if how == "follow" else fade
                f = dict(base, price=p["ask"] if side == "YES" else 1 - p["bid"])
                if rule(f):
                    why = "moved %+.0fc, %s" % (
                        move_c, ("during the game, " if live else "") +
                        ("betting the move was right" if how == "follow" else "betting it went too far"))
                    self.desk.buy(name, p, side, None, why, t, title, url, game)
                    home = PROMOTED.get(name)            # promoted to the Home page: same bet for the Home bot
                    if home and self.main is not None:
                        self.main.buy(home, p, side, None, why, t, title, url, game)
            if not live:
                # Rise Holder + books veto: same bet, skipped when DraftKings + FanDuel say it's 2c+ overpriced
                try:
                    import real
                    pay = p["ask"] if follow == "YES" else 1 - p["bid"]
                    fair = real._books_fair(self.cfg, title, follow)
                    why0 = "moved %+.0fc, betting the move was right" % move_c
                    if fair is not None:
                        why0 += " (books: %.0fc fair)" % (fair * 100)
                        if fair - pay >= 0.01:
                            self.desk.buy(AGREE_BOT, p, follow, None, why0, t, title, url, game)
                        if pay - fair <= 0.02:
                            self.desk.buy(SIZED_RISE_BOT, p, follow, None, why0, t, title, url, game,
                                          stake=BIG_STAKE if fair - pay >= 0.03 else SMALL_STAKE)
                    if fair is None or pay - fair <= 0.02:
                        self.desk.buy(VETO_BOT, p, follow, None, "moved %+.0fc, betting the move was right%s" % (
                            move_c, (" (books: %.0fc fair)" % (fair * 100)) if fair is not None else ""),
                                      t, title, url, game)
                except Exception:
                    pass
        except Exception as e:
            log.info("shadow signal skipped: %s", e)

    def update(self, parsed, t, full_title, market_url, game_of):
        try:
            settles = {r["slug"]: r["settle"] for r in self.con.execute(
                "SELECT m.slug, m.settle FROM core.markets m JOIN paper_positions p ON p.slug=m.slug "
                "WHERE p.status='open' AND m.settle IS NOT NULL")}
            # markets.last_seen for 'closed, no result' handling comes from the core list
            self.desk.update(parsed, t, full_title, market_url, settles, game_of)
            self.con.commit()
        except Exception as e:
            log.info("shadow update skipped: %s", e)
        if t - getattr(self, "_gap_t", 0) >= 600:          # Books Gap check every 10 minutes
            self._gap_t = t
            try:
                self._books_gap(parsed, t, full_title, market_url, game_of)
                self.con.commit()
            except Exception as e:
                log.info("books gap skipped: %s", e)

    def _books_gap(self, parsed, t, full_title, market_url, game_of):
        import os
        import re
        import betsum
        import booklines
        path = booklines.db_path(self.cfg)
        if not os.path.exists(path):
            return
        bcon = sqlite3.connect(path, timeout=5)
        try:
            moved = booklines.recent_up_moves(bcon, t - 1200)     # sportsbook moves in the last 20 minutes
            markets = parsed.values() if isinstance(parsed, dict) else parsed
            for p in markets:
                if (p.get("category") or "").lower() != "sports" or p.get("tt"):
                    continue
                title = full_title(p["slug"], p.get("title") or "")
                if paper.COIN_FLIP_WORDS.search(title or "") or not paper.one_game(title):
                    continue
                if p.get("ask") is None or p.get("bid") is None or p["ask"] - p["bid"] > 0.03:
                    continue
                start = paper.parse_ts(p.get("game_start"))
                if not start or start < t + 300 or start > t + 3 * 86400 or self.desk.is_live(p, title, t):
                    continue
                sport = (tags.tag_of(title or "", p.get("slug") or "") or ("Other",))[0]
                if p["ask"] - p["bid"] <= 0.04 and start >= t + 1800:
                    for side in ("YES", "NO"):
                        pay = p["ask"] if side == "YES" else 1 - p["bid"]
                        for name, sp, lo, hi in DOG_BOTS:
                            if lo <= pay <= hi and (sp is None or sp == sport):
                                self.desk.buy(name, p, side, None, "underdog at %.0fc before the game" % (pay * 100),
                                              t, title, market_url(p["slug"]),
                                              game_of(p["slug"]) if game_of else None)
                best = None
                for side in ("YES", "NO"):
                    m = re.match(r"^(.+) to win$", betsum.summary(title, side) or "")
                    if not m:
                        continue
                    fair = booklines.fair_price(bcon, title, m.group(1), t)
                    if fair is None:
                        continue
                    pay = p["ask"] if side == "YES" else 1 - p["bid"]
                    if not 0.05 <= pay <= 0.90:
                        continue
                    if best is None or fair - pay > best[0]:
                        best = (fair - pay, side, fair, pay, booklines._words(m.group(1)))
                if not best or best[0] > MAX_REAL_GAP:
                    continue
                url, game = market_url(p["slug"]), (game_of(p["slug"]) if game_of else None)
                why = "sportsbooks say %.0fc fair, Polymarket sells it for %.0fc" % (best[2] * 100, best[3] * 100)
                names = []
                if start >= t + 1800:
                    names += [name for name, gap in GAP_BOTS if best[0] >= gap]
                    if best[0] >= 0.03:
                        names.append(GAP_SPORT_BOTS.get(sport, GAP_SPORT_BOTS["Other"]))
                        names += [n for n, lo, hi in GAP_PRICE_BOTS if lo <= best[3] <= hi]
                if sport == "College":
                    names += [n for n, g, lo, hi, h in COLLEGE_CLONES
                              if best[0] >= g and lo <= best[3] <= hi and (h is None or start < t + h * 3600)]
                sized = None
                if best[0] >= 0.03 and start >= t + 1800:
                    sized = BIG_STAKE if best[0] >= 0.08 else SMALL_STAKE
                if start < t + 3600 and best[0] >= 0.03:
                    names.append(LAST_HOUR_BOT)                  # 5-60 minutes before the start
                if best[0] >= 0.02 and any(w & best[4] for w, _d in moved):
                    names.append(MOVED_BOT)
                for name in names:
                    self.desk.buy(name, p, best[1], None, why + (" (books just moved)" if name == MOVED_BOT else ""),
                                  t, title, url, game)
                if sized:
                    self.desk.buy(SIZED_GAP_BOT, p, best[1], None, why, t, title, url, game, stake=sized)
        finally:
            bcon.close()
