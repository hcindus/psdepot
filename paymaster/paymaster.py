#!/usr/bin/env python3
"""
PSD PayMaster — a Quiqlong-style credit-ledger economy for Performance Supply Depot.

Agents earn/spend QL (Quiqlong), SQL (silver = 10 QL), GQL (gold = 100 QL).
Tracks balances + a transaction log (grant / reserve / settle / transfer).

Security (deliberately tighter than the reference):
  - binds to 127.0.0.1 only (loopback)
  - /api/* requires a bearer token (X-Auth-Token)
  - dashboard at /index.html (read-only view)

Endpoints:
  GET /health             (token)  service, currencies, circulation, uptime
  GET /balance            (token)  all accounts
  GET /balance/<agent>    (token)  one account
  GET /log?n=20           (token)  recent transactions
  GET /quote/search       (token)  price by provider (QL rates)
  GET /index.html                   dashboard (served)
  POST /api/grant|reserve|settle|transfer  (token)
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse, parse_qs

BASE = "/root/.openclaw/workspace"
LEDGER_PATH = f"{BASE}/psdepot/paymaster/ledger.json"
TOKEN = os.environ.get("PAYMASTER_TOKEN", "psd-paymaster-local")
PORT = int(os.environ.get("PAYMASTER_PORT", "8903"))
START = time.time()

# Conversion: QL base, SQL = 10 QL, GQL = 100 QL
TIERS = {"QL": 1, "SQL": 10, "GQL": 100}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def load():
    if os.path.exists(LEDGER_PATH):
        try:
            return json.load(open(LEDGER_PATH))
        except Exception:
            pass
    return {"accounts": {}, "log": [], "genesis": _now()}


def save(ledger):
    os.makedirs(os.path.dirname(LEDGER_PATH), exist_ok=True)
    json.dump(ledger, open(LEDGER_PATH, "w"), indent=2)


def circulation(ledger):
    c = {"QL": 0, "SQL": 0, "GQL": 0}
    for a in ledger["accounts"].values():
        for t in c:
            c[t] += a.get(t, 0)
    return c


def _append_log(ledger, kind, src, dst, amount, tier, note=""):
    ledger["log"].append({
        "ts": _now(), "kind": kind, "src": src, "dst": dst,
        "amount": amount, "tier": tier, "note": note,
    })
    ledger["log"] = ledger["log"][-500:]  # cap


def _credit(ledger, agent, tier, amount):
    a = ledger["accounts"].setdefault(agent, {"QL": 0, "SQL": 0, "GQL": 0})
    a[tier] = a.get(tier, 0) + amount


def _debit(ledger, agent, tier, amount):
    a = ledger["accounts"].get(agent)
    if not a or a.get(tier, 0) < amount:
        return False
    a[tier] -= amount
    return True


def grant(ledger, agent, tier, amount, note=""):
    _credit(ledger, agent, tier, amount)
    _append_log(ledger, "grant", "paymaster", agent, amount, tier, note)
    save(ledger)
    return True


def settle(ledger, src, dst, tier, amount, note=""):
    if not _debit(ledger, src, tier, amount):
        return False
    _credit(ledger, dst, tier, amount)
    _append_log(ledger, "settle", src, dst, amount, tier, note)
    save(ledger)
    return True


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self):
        p = f"{BASE}/psdepot/paymaster/index.html"
        if not os.path.exists(p):
            self._json({"error": "dashboard missing"}, 404)
            return
        body = open(p, "rb").read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return self.headers.get("X-Auth-Token") == TOKEN

    def do_GET(self):
        u = urlparse(self.path)
        ledger = load()
        if u.path == "/index.html" or u.path == "/":
            self._html()
            return
        if not self._authed():
            self._json({"error": "unauthorized"}, 401)
            return
        if u.path == "/health":
            self._json({"ts": _now(), "service": "psd-paymaster",
                        "currencies": list(TIERS), "circulation": circulation(ledger),
                        "uptime_s": int(time.time() - START)})
        elif u.path == "/balance":
            self._json({"circulation": circulation(ledger), "accounts": ledger["accounts"]})
        elif u.path.startswith("/balance/"):
            agent = u.path.split("/balance/", 1)[1]
            self._json({"agent": agent, "balance": ledger["accounts"].get(agent, {})})
        elif u.path == "/log":
            n = int(parse_qs(u.query).get("n", ["20"])[0])
            self._json({"log": ledger["log"][-n:]})
        elif u.path == "/quote/search":
            # simulated QL provider rates (would tie to a real provider later)
            self._json({"providers": [
                {"provider": "psdepot-desk", "QL": 1.00, "note": "base"},
                {"provider": "closeter", "QL": 1.00, "note": "sales"},
                {"provider": "mylsixs", "QL": 1.00, "note": "mail"},
            ]})
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authed():
            self._json({"error": "unauthorized"}, 401)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            data = {}
        ledger = load()
        kind = u.path.replace("/api/", "")
        if kind == "grant":
            ok = grant(ledger, data.get("agent", ""), data.get("tier", "QL"),
                       int(data.get("amount", 0)), data.get("note", ""))
        elif kind == "settle":
            ok = settle(ledger, data.get("src", ""), data.get("dst", ""),
                        data.get("tier", "QL"), int(data.get("amount", 0)), data.get("note", ""))
        elif kind == "reserve":
            # reserve = grant a hold; keep simple: record a pending log entry
            _append_log(ledger, "reserve", data.get("src", ""), data.get("dst", ""),
                        int(data.get("amount", 0)), data.get("tier", "QL"), data.get("note", ""))
            save(ledger); ok = True
        else:
            self._json({"error": f"unknown op {kind}"}, 400); return
        self._json({"ok": ok, "op": kind})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"💰 PSD PayMaster on 127.0.0.1:{PORT} (token-gated)")
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
