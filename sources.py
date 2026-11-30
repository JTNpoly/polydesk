"""
Extra information sources for the Signal Lab.

Reads public prices from Kalshi and from the main (international) Polymarket
exchange, then matches their markets to Polymarket US markets by question
text. Read-only: nothing here trades or needs an account.
"""

import difflib
import json
import logging
import re
import time
from datetime import datetime

log = logging.getLogger("polydesk")

STOP = {
    "will", "the", "a", "an", "be", "in", "on", "by", "of", "to", "at", "for",
    "is", "are", "and", "or", "vs", "v", "before", "after", "end", "this",
    "with", "than", "more", "game", "market", "who", "which", "what", "does",
    "do", "win", "wins", "winner", "yes", "no",
}
MONTHS = {
    "jan": "january", "feb": "february", "mar": "march", "apr": "april",
    "jun": "june", "jul": "july", "aug": "august", "sep": "september",
    "sept": "september", "oct": "october", "nov": "november", "dec": "december",
}


# Words that change WHAT the bet is. If one question says "semifinal" and the
# other says "playoff", or "champion" vs "make the title game", they're different
# bets even if everything else matches. These must agree exactly.
STAGE = {
    "semifinal": "semifinal", "semi": "semifinal", "quarterfinal": "quarterfinal", "final": "final",
    "game": "game", "champion": "win", "winner": "win", "conference": "conference",
    "eastern": "conference", "western": "conference", "east": "conference", "west": "conference",
    "division": "division", "mvp": "mvp", "nominee": "nominee", "nomination": "nominee",
    "nominated": "nominee", "round": "round", "top": "top", "relegated": "relegated",
    "relegation": "relegated", "promoted": "promoted", "promotion": "promoted",
}


def stage_words(text):
    out = set()
    for w in re.findall(r"[a-z]+", (text or "").lower()):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w in STAGE:
            out.add(STAGE[w])
    return out


NAME_SKIP = {"will", "who", "which", "what", "when", "how", "the", "a", "an", "university", "of"}


def name_words(text):
    """Capitalized words (names of teams, players, places), normalized like tokens."""
    out = set()
    for i, w in enumerate(re.findall(r"[A-Za-z][A-Za-z.'&]*", text or "")):
        if not w[0].isupper():
            continue
        t = tokens(w)
        if t and t[0] not in NAME_SKIP:
            out.add(t[0])
    return out


def tokens(text):
    text = (text or "").lower()
    text = text.replace("$", " ").replace(",", "").replace("%", " pct ")
    out = []
    for t in re.findall(r"[a-z0-9.]+", text):
        t = t.strip(".")
        if not t or t in STOP:
            continue
        t = MONTHS.get(t, t)
        if len(t) > 4 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss") and not t[-2].isdigit():
            t = t[:-1]  # cuts -> cut, rates -> rate
        out.append(t)
    return out


def numbers(toks):
    return {t for t in toks if any(c.isdigit() for c in t)}


def parse_date(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def price(x):
    if isinstance(x, dict):
        x = x.get("value")
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v / 100.0 if v > 1.5 else v


# --------------------------------------------------------------------------- #
# Fetchers - each returns a list of
#   {src, id, title, bid, ask, end, url}
# with bid/ask being the YES price in dollars.
# --------------------------------------------------------------------------- #

def fetch_kalshi(api, max_pages=160):
    out, cursor = [], None
    for _ in range(max_pages):
        params = {"status": "open", "limit": 500, "mve_filter": "exclude"}
        if cursor:
            params["cursor"] = cursor
        data = api.get("/trade-api/v2/markets", params) or {}
        for m in data.get("markets") or []:
            bid = price(m.get("yes_bid_dollars"))
            ask = price(m.get("yes_ask_dollars"))
            if bid is None:
                bid = price(m.get("yes_bid"))
            if ask is None:
                ask = price(m.get("yes_ask"))
            if bid is None or ask is None or bid <= 0 or ask >= 1 or ask < bid:
                continue
            title = m.get("title") or ""
            sub = m.get("yes_sub_title") or m.get("subtitle") or ""
            if sub and sub.lower() not in title.lower():
                title = "%s - %s" % (title, sub)
            out.append({
                "src": "Kalshi", "id": m.get("ticker"), "title": title,
                "bid": bid, "ask": ask,
                "end": parse_date(m.get("close_time") or m.get("expected_expiration_time")),
                "url": "https://kalshi.com/markets/%s" % (m.get("event_ticker") or m.get("ticker") or ""),
            })
        cursor = data.get("cursor")
        if not cursor:
            break
    return out


def _poly_intl_item(m):
    outcomes = m.get("outcomes")
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except ValueError:
            outcomes = None
    if not outcomes or [str(o).lower() for o in outcomes] != ["yes", "no"]:
        return None  # only plain Yes/No questions, so "Yes" means the same thing
    bid, ask = price(m.get("bestBid")), price(m.get("bestAsk"))
    if bid is None or ask is None or bid <= 0 or ask >= 1 or ask < bid:
        return None
    return {"src": "Polymarket", "id": m.get("slug") or str(m.get("id")),
            "title": m.get("question") or "", "bid": bid, "ask": ask,
            "end": parse_date(m.get("endDate")),
            "url": "https://polymarket.com/market/%s" % (m.get("slug") or "")}


def fetch_poly_intl(api, max_pages=300, page=500):
    """
    Main Polymarket refuses big page offsets (HTTP 422), so flip pages with
    its cursor instead ("keyset" paging). If that fails part-way, keep what
    we already have instead of throwing it all away.
    """
    out, seen, cursor = [], set(), None
    for _ in range(max_pages):
        params = {"active": "true", "closed": "false", "limit": page}
        if cursor:
            params["after_cursor"] = cursor
        try:
            data = api.get("/markets/keyset", params) or {}
        except Exception as e:
            if not out:
                raise
            log.warning("main Polymarket paging stopped early (%s); using %d markets", e, len(out))
            break
        batch = data.get("markets") if isinstance(data, dict) else data
        batch = batch or []
        for m in batch:
            key = m.get("slug") or str(m.get("id"))
            if key in seen:
                continue
            seen.add(key)
            item = _poly_intl_item(m)
            if item:
                out.append(item)
        cursor = data.get("next_cursor") if isinstance(data, dict) else None
        if not batch or not cursor:
            break
    return out


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #

def names_agree(us_title, other_title, us_tokens, other_tokens):
    """
    The team/player a market is about must be the same on both sides.
    For "Something - Texas Tech", every word of "Texas Tech" must be in the other
    question, and the other question can't name extra people/teams we don't have.
    """
    if " - " in us_title:
        subject = us_title.rsplit(" - ", 1)[1]
        need = {t for t in tokens(subject) if t not in NAME_SKIP}
        if need and not need <= other_tokens:
            return False
    extra = name_words(other_title) - us_tokens
    return not extra


class Matcher:
    """Finds the same question on another exchange, by text similarity."""

    def __init__(self, others, min_score=0.75, max_end_gap_days=3):
        self.min_score = min_score
        self.max_gap = max_end_gap_days * 86400
        self.items = []
        self.index = {}
        self.by_id = {}
        for o in others:
            toks = tokens(o["title"])
            if len(toks) < 2:
                continue
            item = (o, set(toks), numbers(toks), " ".join(sorted(toks)), stage_words(o["title"]))
            i = len(self.items)
            self.items.append(item)
            self.by_id[o["id"]] = i
            for t in set(toks):
                self.index.setdefault(t, []).append(i)

    def match(self, title, end=None, slug=None):
        if slug and slug in self.by_id:  # identical slug on both Polymarkets
            o = self.items[self.by_id[slug]][0]
            if stage_words(o["title"]) == stage_words(title):
                return o, 1.0
        toks = tokens(title)
        if len(set(toks)) < 3:  # too short to know what the question is
            return None, 0.0
        tset, nums = set(toks), numbers(toks)
        stages = stage_words(title)
        # candidates: markets sharing this title's two rarest words
        known = [t for t in tset if t in self.index]  # words the other site also uses
        if len(known) < 2:
            return None, 0.0
        rare = sorted(known, key=lambda t: len(self.index[t]))[:3]
        cands = set()
        for t in rare:
            ids = self.index.get(t, ())
            if len(ids) <= 400:
                cands.update(ids)
        joined = " ".join(sorted(toks))
        best, best_score, second = None, 0.0, 0.0
        for i in cands:
            o, oset, onums, ojoined, ostages = self.items[i]
            if onums != nums:  # numbers (dates, prices, lines) must match exactly
                continue
            if ostages != stages:  # semifinal vs playoff, champion vs title game...
                continue
            if not names_agree(title, o["title"], tset, oset):
                continue  # e.g. "Texas Tech" vs "Texas"
            if end and o["end"] and abs(end - o["end"]) > self.max_gap:
                continue
            inter = len(tset & oset)
            jac = inter / float(len(tset | oset))
            if jac < 0.4:
                continue
            # Both questions must be mostly covered by the shared words, so a bare
            # name like "Caleb Williams" can't match "Caleb Williams: most passing yards..."
            both = 0.5 * (inter / float(len(tset)) + inter / float(len(oset)))
            ratio = difflib.SequenceMatcher(None, joined, ojoined).ratio()
            score = 0.7 * both + 0.3 * ratio
            if score > best_score:
                best, best_score, second = o, score, best_score
            elif score > second:
                second = score
        if best is None or best_score < self.min_score:
            return None, 0.0
        if best_score - second < 0.05:  # two look-alikes: too risky
            return None, 0.0
        return best, best_score


# --------------------------------------------------------------------------- #
# Background refresher
# --------------------------------------------------------------------------- #

class CrossMarkets:
    """Keeps fresh Kalshi + Polymarket prices and US matches, in a thread."""

    def __init__(self, cfg, api_factory):
        self.cfg = cfg
        self.kalshi_api = api_factory(cfg.get("kalshi_api_base", "https://api.elections.kalshi.com"))
        self.poly_api = api_factory(cfg.get("poly_intl_api_base", "https://gamma-api.polymarket.com"))
        self.links = {}   # us_slug -> list of (other, score)
        self.updated = 0.0
        self.counts = {}
        self.errors = {}

    def refresh(self, us_markets):
        """us_markets: dict slug -> parsed US market (needs title, end)."""
        fresh = {}
        for name, fn, api in (("Kalshi", fetch_kalshi, self.kalshi_api),
                              ("Polymarket", fetch_poly_intl, self.poly_api)):
            if not self.cfg.get("use_" + name.lower(), True):
                continue
            t0 = time.time()
            try:
                others = fn(api)
                self.errors.pop(name, None)
            except Exception as e:
                log.warning("%s fetch failed: %s", name, e)
                self.errors[name] = str(e)[:200]
                continue
            m = Matcher(others, min_score=self.cfg.get("match_min_score", 0.75))
            n = 0
            for slug, us in us_markets.items():
                o, score = m.match(us["title"], parse_date(us.get("end")), slug)
                if o:
                    fresh.setdefault(slug, []).append((o, score))
                    n += 1
            self.counts[name] = {"markets": len(others), "matched": n}
            log.info("%s: %d markets, %d matched to Polymarket US (%.0fs)",
                     name, len(others), n, time.time() - t0)
        self.links = fresh
        self.updated = time.time()
