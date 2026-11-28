"""
Phone alerts for Poly Desk, through the free ntfy app (ntfy.sh). No account needed.

The robot buzzes your phone if it stops scanning for a while, and again when it
recovers. The secret alert name lives only on your server (config.local.json),
never on GitHub, so nobody else can read your alerts.
"""

import json
import logging
import os
import secrets
import threading
import time
import urllib.request

log = logging.getLogger("polydesk")

NTFY = "https://ntfy.sh/"


def ensure_topic(here, cfg):
    """Make up a secret alert name the first time, and save it on the server only."""
    if cfg.get("ntfy_topic"):
        return cfg["ntfy_topic"]
    topic = "polydesk-" + secrets.token_hex(6)
    path = os.path.join(here, "config.local.json")
    data = {}
    if os.path.exists(path):
        with open(path) as f:
            data = json.load(f)
    data["ntfy_topic"] = topic
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(path, 0o600)
    cfg["ntfy_topic"] = topic
    log.info("created phone alert name %s", topic)
    return topic


def send(cfg, title, message, priority="default", tags=""):
    topic = cfg.get("ntfy_topic")
    if not topic:
        return False
    req = urllib.request.Request(NTFY + topic, data=message.encode("utf-8"), method="POST",
                                 headers={"Title": title, "Priority": priority, "Tags": tags})
    try:
        with urllib.request.urlopen(req, timeout=15):
            return True
    except Exception as e:
        log.warning("phone alert failed: %s", e)
        return False


class Watchdog:
    """Checks every minute that scans keep finishing; buzzes the phone if not."""

    def __init__(self, cfg, db_connect, iso):
        self.cfg = cfg
        self.db_connect = db_connect
        self.iso = iso
        self.started = time.time()
        self.alerted = False

    def _status(self):
        con = self.db_connect(self.cfg["db_path"])
        try:
            return {r["k"]: r["v"] for r in con.execute("SELECT k, v FROM status")}
        finally:
            con.close()

    def check(self):
        st = self._status()
        now = time.time()
        stall = self.cfg.get("alert_after_minutes", 15) * 60
        last = float(st["last_cycle"]) if st.get("last_cycle") else None
        prog = float(st["scan_progress_ts"]) if st.get("scan_progress_ts") else 0
        newest = max(last or 0, prog if st.get("scan_progress") else 0)
        if now - self.started < stall:
            return  # just started: give it time
        stuck = (now - newest) > stall
        if stuck and not self.alerted:
            err = st.get("last_error") or "no error message"
            send(self.cfg, "Poly Desk stopped scanning",
                 "No market scan has finished in %d minutes (last: %s).\nLast error: %s\n"
                 "Send a screenshot of the dashboard to Claude." % (
                     int((now - newest) / 60), self.iso(newest) if newest else "never", err[:300]),
                 priority="high", tags="warning")
            self.alerted = True
        elif not stuck and self.alerted:
            send(self.cfg, "Poly Desk is back", "Scanning again. All good.", tags="white_check_mark")
            self.alerted = False

    def run_forever(self):
        while True:
            try:
                self.check()
            except Exception:
                log.exception("watchdog check failed")
            time.sleep(60)


def start(here, cfg, db_connect, iso):
    ensure_topic(here, cfg)
    w = Watchdog(cfg, db_connect, iso)
    threading.Thread(target=w.run_forever, daemon=True).start()
    return w
