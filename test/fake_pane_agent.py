#!/usr/bin/env python3
"""Stands in for herdr-acp and its pane in the CIO-224 replay. Records what would be typed into
the pane, answers like an agent that replies within a second, and never ends the turn (herdr-acp
did not while Herdr kept reporting the CTO pane as working). A session/cancel is recorded as the
Esc herdr-acp presses, and answered as herdr-acp answers it."""
import json, os, sys, threading, time, uuid
PANE, LOCK = os.environ["FAKE_PANE_FILE"], threading.Lock()
def rec(kind, text=""):
    with open(PANE, "a") as f:
        f.write(json.dumps({"t": time.strftime("%H:%M:%S"), "pid": os.getpid(), "kind": kind, "text": text}) + "\n")
def send(msg):
    with LOCK:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n"); sys.stdout.flush()
def reply_like_an_agent(sid):
    time.sleep(1.0)
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "(replay) noted"}}}})
pending = None
for line in sys.stdin:
    try:
        m = json.loads(line)
    except ValueError:
        continue
    meth, mid = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"id": mid, "result": {"protocolVersion": 1, "agentInfo": {"name": "herdr-acp", "version": "0.0.1"}}})
    elif meth == "session/new":
        send({"id": mid, "result": {"sessionId": str(uuid.uuid4())}})
    elif meth == "session/prompt":
        rec("typed", "\n".join(b.get("text", "") for b in m["params"].get("prompt", []) if b.get("type") == "text"))
        pending = mid
        threading.Thread(target=reply_like_an_agent, args=(m["params"].get("sessionId"),), daemon=True).start()
    elif meth == "session/cancel":
        rec("ESC")
        if pending is not None:
            send({"id": pending, "result": {"stopReason": "cancelled"}})
            pending = None
    elif mid is not None:
        send({"id": mid, "error": {"code": -32601, "message": f"method not found: {meth}"}})
