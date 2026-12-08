#!/usr/bin/env python3
"""Agent status API — stdlib only (no Flask). Serves live on/off per agent as JSON.

GET /api/agent-status -> {total, online, offline, agents:[{name,state,working,since}]}
"""
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, HTTPServer

BASE = "/root/.openclaw/workspace"
STATUS = f"{BASE}/data/agent_status.json"
SANDBOXES = f"{BASE}/aocros/agent_sandboxes"
PAYMASTER = f"{BASE}/psdepot/paymaster/ledger.json"
DB = f"{BASE}/DepotChaos/depot_chaos.db"
PORT = int(os.environ.get("AGENT_STATUS_PORT", "8085"))


def roster():
    if os.path.isdir(SANDBOXES):
        return sorted(n for n in os.listdir(SANDBOXES)
                      if os.path.isdir(os.path.join(SANDBOXES, n)))
    return []


def build_status():
    try:
        st = json.load(open(STATUS))
    except Exception:
        st = {}
    try:
        pm = json.load(open(PAYMASTER))
        balances = pm.get("accounts", {})
        pm_log = pm.get("log", [])
    except Exception:
        balances, pm_log = {}, []
    # most recent activity per agent (from the paymaster transaction log)
    recent = {}
    for t in pm_log[-400:]:
        for who in (t.get("src"), t.get("dst")):
            if who and who not in ("paymaster", "work"):
                recent.setdefault(who, t)
    # latest deliverable per agent (from DepotChaos work_log — the ledger)
    work = {}
    try:
        con = sqlite3.connect(f"{BASE}/DepotChaos/depot_chaos.db", timeout=30)
        con.row_factory = sqlite3.Row
        for r in con.execute("SELECT agent, result FROM work_log ORDER BY id DESC LIMIT 600").fetchall():
            work.setdefault(r["agent"], r["result"])
        con.close()
    except Exception:
        pass
    agents, online, dormant = [], 0, 0
    for name in roster():
        s = st.get(name, {})
        state = s.get("state", "offline")
        jobs = s.get("jobs_done", [])
        # dormancy: at-post but no work done in >24h → dormant + reason
        if state == "active" and not jobs and _stale(s.get("last_activity", ""), 24):
            state = "dormant"
        if state in ("active", "working"):
            online += 1
        if state == "dormant":
            dormant += 1
        a = recent.get(name, {})
        agents.append({
            "name": name,
            "state": state,
            "working": state == "working",
            "current_task": s.get("current_task", ""),
            "jobs_done": len(jobs),
            "last_deliverable": work.get(name, ""),
            "last_activity": s.get("last_activity", ""),
            "dormant_since": s.get("dormant_since", ""),
            "dormant_reason": s.get("dormant_reason", "") or ("no work in 24h" if state == "dormant" else ""),
            "balance": balances.get(name, {}),
            "activity": {"kind": a.get("kind", ""), "amount": a.get("amount", 0),
                         "tier": a.get("tier", ""), "ts": a.get("ts", ""),
                         "dst": a.get("dst", ""), "src": a.get("src", "")},
        })
    # PayMaster activity feed (recent QL transactions)
    paymaster_activity = [
        {"ts": t.get("ts", ""), "kind": t.get("kind", ""), "src": t.get("src", ""),
         "dst": t.get("dst", ""), "amount": t.get("amount", 0), "tier": t.get("tier", "")}
        for t in pm_log[-20:]
    ][::-1]

    # PSD log events — unified feed of ALL business activity (orders + QL + agent work)
    events = []
    try:
        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        for r in con.execute(
            "SELECT po, customer_name, total, status, ts FROM orders "
            "WHERE po IS NOT NULL AND po != '' ORDER BY id DESC LIMIT 30").fetchall():
            events.append({"ts": (r["ts"] or "")[:16], "type": "order",
                           "text": f"{r['po']} {r['customer_name']} ${r['total']:.2f} [{r['status']}]"})
        con.close()
    except Exception:
        pass
    for t in pm_log[-30:]:
        events.append({"ts": (t.get("ts", "") or "")[:16], "type": "ql",
                       "text": f"{t.get('kind')} {t.get('src')}→{t.get('dst')} {t.get('amount')} {t.get('tier')}"})
    for name, s in st.items():
        for task in (s.get("jobs_done") or [])[-3:]:
            events.append({"ts": (s.get("last_activity", "") or "")[:16], "type": "agent",
                           "text": f"{name} · {task}"})
    events.sort(key=lambda x: x["ts"], reverse=True)
    psd_events = events[:40]

    return {"total": len(agents), "online": online, "dormant": dormant,
            "offline": len(agents) - online - dormant, "agents": agents,
            "paymaster_activity": paymaster_activity, "psd_events": psd_events}


def _stale(iso, hours):
    """True if an ISO timestamp is older than `hours`."""
    if not iso:
        return False
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(iso)
        return (datetime.now(dt.tzinfo) - dt).total_seconds() > hours * 3600
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/api/agent-status"):
            self._send(build_status())
        elif self.path == "/health":
            self._send({"status": "ok", "service": "agent-status"})
        else:
            self._send({"error": "not found"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"🎄 Agent status API on :{PORT}")
    HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
