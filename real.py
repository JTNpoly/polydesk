"""
Real Polymarket US account link (step 1: READ ONLY).

Reads the key the user saved on the server (polymarket_key.txt: line 1 key id, line 2 secret; never in GitHub)
and checks the account balance with Polymarket's official Python SDK (pip package 'polymarket-us').
No orders are sent from this file. Trading comes later, after a practice day and the user's go-ahead.
"""
import json
import logging
import os
import time

log = logging.getLogger("polydesk")
HERE = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(HERE, "polymarket_key.txt")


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
        client = PolymarketUS(key_id=key[0], secret_key=key[1])
        fn = _find(client, "account", "balances") or _find(client, "accounts", "balances") \
            or _find(client, "account_balances")
        if fn is None:
            out["why"] = "connected tool, but couldn't find the balance call (tell Claude)"
            return out
        data = _as_dict(fn())
        out["connected"] = True
        out["why"] = "key works (read only, no bets placed)"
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
