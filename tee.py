"""Sits between buzz-acp and herdr-acp on stdio. The agent in the pane stays oblivious.

    buzz-acp --agent-command python --agent-args=tee.py,--channel,<id>,--pane,<pane>

Downstream (buzz-acp → herdr-acp): every JSON-RPC line is forwarded unchanged, except
`session/prompt`, whose text is reduced to just the humans' messages ("alice: hello") so the
agent burns no context on Buzz's routing boilerplate.
Upstream (herdr-acp → buzz-acp): every line is forwarded unchanged so buzz-acp keeps its typing
indicator and observer feed; on the side, everything the pane does (humans typing in it, the
agent's text, tool calls) is posted to the channel as the agent via the `buzz` CLI, so the
channel and the pane are one shared session. Env comes from bin/herdr-buzz.

Edit the templates below to change what gets posted. `--tools none` skips tool calls.

A Buzz event reaches the pane once. buzz-acp gives up on a turn after `--idle-timeout` seconds
without a line from us: it cancels the turn, restarts this process and sends the same events
again, up to 10 times. A pane agent that has been quiet that long is usually just working, so
the ids of the events already typed are kept in the plugin's state dir (`<pane>.seen`) and are
not typed again, and that give-up cancel is answered here instead of reaching the pane as Esc.
A cancel a person sends from Buzz still presses Esc.
"""

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from typing import NamedTuple

# ---- what gets posted (edit freely) ----------------------------------------------------
TOOL_START = "▸ {title}"
TOOL_DONE = "✓ {title}{out}"     # {out} = result excerpt as a code block, "" when there was none
TOOL_FAIL = "✗ {title}{out}"
OUT_LINES, OUT_CHARS = 8, 600    # how much of a tool result to show
AGENT_TEXT = "{text}"          # every assistant text block, as it appears
PANE_INPUT = "{text}"          # a human typing in the pane: posted AS the pane's owner (BUZZ_OWNER_NSEC)
TITLE_MAX = 120
TEE_SESSION = "tee-session"    # id of the session/new the tee sends on the client's behalf

# buzz-acp's prompt, one block per event:
#   "Event ID: <hex>\nChannel: …\nKind: …\nFrom: alice (npub…, hex: …)\nTime: …\nContent: <text>\nTags: […]"
EVENT = re.compile(r"(?:^Event ID: (\S+)\n(?:(?!From: |Event ID: )[^\n]*\n)*?)?"
                   r"^From: (\S+)(?:[^\n]*hex: ([0-9a-f]{64}))?[^\n]*\n.*?^Content: ?(.*?)\n(?:Tags:|\Z)", re.S | re.M)
SEEN_KEEP = 500        # event ids remembered per pane; buzz-acp sends a batch again within minutes
IDLE_TIMEOUT = 120.0   # buzz-acp's --idle-timeout when our parent doesn't say (bin/herdr-buzz sets this)


class Event(NamedTuple):
    id: str    # Buzz event id; "" when the block carried none
    who: str
    key: str   # the author's pubkey; "" when the block carried none
    what: str


def events_of(blocks: list[str]) -> list[Event]:
    """The Buzz events in buzz-acp's prompt blocks."""
    return [Event(i, who, key, what.strip()) for b in blocks for i, who, key, what in EVENT.findall(b)]


def render_events(events: list[Event], owner: str) -> list[str]:
    """One block; the pane's owner speaks unlabeled, anyone else is 'who: what'."""
    return ["\n\n".join(e.what if owner and e.key == owner else f"{e.who}: {e.what}" for e in events)]


def new_events(events: list[Event], echoes: list[str], seen=()) -> list[Event] | None:
    """`events` minus our own echoes (pane input the tee posted as the owner, coming back through
    Buzz) and minus those already typed into the pane (`seen` ids). None when events came and
    none is left; [] when there were none (a heartbeat), which callers forward unchanged."""
    kept = [e for e in events if e.what not in echoes and e.id not in seen]
    return kept if kept or not events else None


def excerpt(update: dict) -> str:
    """First lines of a tool result, fenced; '' when the result carried no text."""
    text = "".join((c.get("content") or {}).get("text", "") for c in update.get("content") or [] if isinstance(c, dict))
    lines = text.strip().splitlines()
    if not lines:
        return ""
    body = "\n".join(lines[:OUT_LINES])[:OUT_CHARS]
    more = " …" if len(lines) > OUT_LINES or len(text.strip()) > OUT_CHARS else ""
    return f"\n```\n{body}{more}\n```"


class Renderer:
    """One session_update -> the line to post (or None). Remembers tool titles across updates."""

    def __init__(self, tools: bool = True):
        self.titles, self.tools = {}, tools

    def render(self, update: dict) -> str | None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            return AGENT_TEXT.format(text=update["content"].get("text", ""))
        if kind == "user_message_chunk":
            return PANE_INPUT.format(text=update["content"].get("text", ""))
        if not self.tools:
            return None
        if kind == "tool_call":
            title = (update.get("title") or "tool")[:TITLE_MAX]
            self.titles[update.get("toolCallId")] = title
            return TOOL_START.format(title=title)
        if kind == "tool_call_update":
            title = self.titles.get(update.get("toolCallId"), "tool")
            st = update.get("status")
            if st in ("completed", "failed"):
                return (TOOL_DONE if st == "completed" else TOOL_FAIL).format(title=title, out=excerpt(update))
        return None


# ---- plumbing --------------------------------------------------------------------------
class Poster:
    """Posts to the channel in order, off the pipe threads."""

    def __init__(self, channel: str):
        self.channel, self.q = channel, queue.Queue()
        self.owner = os.environ.get("BUZZ_OWNER_NSEC")
        self.echoes = []  # texts posted as the owner; Buzz will hand them back as prompts
        threading.Thread(target=self._run, daemon=True).start()

    def post(self, text: str) -> None:
        """As the agent."""
        self._put(text, dict(os.environ))

    def post_as_owner(self, text: str) -> None:
        """As the pane's owner: their own key, no agent auth tag. As the agent when no owner key is set."""
        if not self.owner:
            return self.post(text)
        env = {**os.environ, "BUZZ_PRIVATE_KEY": self.owner}
        env.pop("BUZZ_AUTH_TAG", None)
        if self._put(text, env):
            self.echoes = (self.echoes + [text.strip()])[-20:]

    def _put(self, text: str, env: dict) -> bool:
        if not text.strip():
            return False
        self.q.put((text, env))
        return True

    def _run(self) -> None:
        while True:
            text, env = self.q.get()
            try:
                r = subprocess.run(["buzz", "messages", "send", "--channel", self.channel, "--content", "-"],
                                   input=text, capture_output=True, text=True, env=env)
                if r.returncode:
                    raise RuntimeError(r.stderr.strip()[:300])
            except Exception as e:  # the thread must outlive a missing/broken `buzz`
                print(f"tee: post failed: {e}", file=sys.stderr, flush=True)


class Seen:
    """Ids of the Buzz events already typed into this pane. On disk, because buzz-acp restarts
    the tee before it sends a batch again."""

    def __init__(self, path: str | None = None):
        self.path, self.ids = path, []
        if path:
            try:
                with open(path) as f:
                    self.ids = f.read().split()[-SEEN_KEEP:]
            except OSError:
                pass  # nothing typed into this pane yet

    def __contains__(self, event_id: str) -> bool:
        return event_id in self.ids

    def add(self, ids: list[str]) -> None:
        self._save((self.ids + ids)[-SEEN_KEEP:])

    def forget(self, ids: list[str]) -> None:
        self._save([i for i in self.ids if i not in ids])

    def _save(self, ids: list[str]) -> None:
        self.ids = ids
        if not self.path:
            return
        try:
            with open(self.path + ".tmp", "w") as f:
                f.write("\n".join(ids) + "\n")
            os.replace(self.path + ".tmp", self.path)
        except OSError as e:  # delivery goes on; only the memory across restarts is lost
            print(f"tee: {self.path} not written: {e}", file=sys.stderr, flush=True)


class Tee:
    """The two pipe directions between `client` (buzz-acp's side of our stdio) and `child`
    (herdr-acp), plus the reply path for prompts the tee answers itself."""

    def __init__(self, child, client, poster, renderer: Renderer, owner: str, raw: bool = False,
                 seen: Seen | None = None, idle: float = IDLE_TIMEOUT):
        self.child, self.client, self.poster, self.renderer, self.owner = child, client, poster, renderer, owner
        # what the pane sees for a prompt's (blocks, surviving events): the humans' messages, or buzz-acp's text under --raw-prompt
        self.transform = (lambda blocks, events: blocks) if raw else (lambda blocks, events: render_events(events, owner))
        self.lock = threading.Lock()  # one writer to `client` at a time
        self.turn = threading.Event()  # a session/prompt is unanswered
        self.seen = Seen() if seen is None else seen
        self.idle = idle  # buzz-acp's --idle-timeout
        self.prompt = None  # (JSON-RPC id, event ids typed) of the prompt the child is working on
        self.answered = set()  # prompt ids the tee answered while the child still held them; the child's answer is dropped
        self.heard = 0.0  # monotonic time buzz-acp last had a line from us in this turn (its idle timer runs from there)

    def reply(self, msg: dict) -> None:
        with self.lock:
            self.client.write((json.dumps(msg) + "\n").encode())
            self.client.flush()

    def answer(self, prompt_id, stop: str) -> None:
        """End a prompt's turn ourselves."""
        self.turn.clear()
        self.reply({"jsonrpc": "2.0", "id": prompt_id, "result": {"stopReason": stop}})

    def downstream(self, src) -> None:
        """Forward src -> child. A session/prompt's text blocks go through `new_events` and
        `transform`; one with nothing new in it (our own owner-posted pane input echoing back, or
        events already typed) is answered with end_turn and never reaches the pane. A
        session/cancel from buzz-acp's idle timer is answered here and never reaches it either."""
        dst = self.child.stdin
        for line in src:
            try:
                msg = json.loads(line)
            except ValueError:
                msg = {}
            method, typed = msg.get("method"), []
            if method == "session/prompt":
                self.turn.set()  # buzz-acp reads our stdout only while it waits for this answer
                self.heard = time.monotonic()
                try:
                    blocks = msg["params"].get("prompt", [])
                    texts = [b["text"] for b in blocks if b.get("type") == "text"]
                    if len(texts) == len(blocks):
                        came = events_of(texts)
                        again = [e.id[:12] for e in came if e.id in self.seen]
                        if again:
                            print(f"tee: already typed into the pane, not typed again: {' '.join(again)}", file=sys.stderr, flush=True)
                        events = new_events(came, self.poster.echoes, self.seen)
                        if events is None:
                            self.answer(msg.get("id"), "end_turn")
                            continue
                        if events:
                            typed = [e.id for e in events if e.id]
                            msg["params"]["prompt"] = [{"type": "text", "text": t} for t in self.transform(texts, events)]
                            line = (json.dumps(msg) + "\n").encode()
                except (KeyError, TypeError) as e:
                    print(f"tee: prompt not reduced: {e!r}", file=sys.stderr, flush=True)
                self.prompt = (msg.get("id"), typed)
                if typed:
                    self.seen.add(typed)  # before the write: the child may answer, or fail, at once
            elif method == "session/cancel" and self.prompt and time.monotonic() - self.heard >= self.idle - 1:
                # buzz-acp's idle timer giving up, not a person pressing stop (that comes sooner after
                # our last line). The pane's agent is usually just working, so it gets no Esc. buzz-acp
                # now restarts us and sends the batch again, and `seen` keeps it out of the pane.
                print("tee: buzz-acp gave up on a quiet turn; the pane is left alone", file=sys.stderr, flush=True)
                self.answered.add(self.prompt[0])
                self.answer(self.prompt[0], "cancelled")
                self.prompt = None
                continue
            try:
                dst.write(line)
                dst.flush()
            except OSError:  # the child is gone and nothing was typed: buzz-acp's retry must reach the pane
                if typed:
                    self.seen.forget(typed)
                raise
            if msg.get("method") == "initialize":
                # buzz-acp only opens a session on the first channel message; open one now so the pane
                # is mirrored from the start. herdr-acp re-keys its tail when the real session arrives.
                dst.write((json.dumps({"jsonrpc": "2.0", "id": TEE_SESSION, "method": "session/new",
                                       "params": {"cwd": "/", "mcpServers": []}}) + "\n").encode())
                dst.flush()
        dst.close()

    def upstream(self, src) -> None:
        """Forward src -> client (while a turn is open) and post every session/update to the channel."""
        for line in src:
            try:
                msg = json.loads(line)
            except ValueError:
                msg = {}
            if msg.get("id") == TEE_SESSION:
                continue  # answer to our own early session/new; buzz-acp never asked
            answer = "method" not in msg and msg.get("id") is not None  # the child's answer to a request
            if answer and msg["id"] in self.answered:
                self.answered.discard(msg["id"])
                continue  # the tee ended this turn already
            # Between turns buzz-acp does not read this pipe, so forwarding would block once it fills
            # (64 KB) and stall everything behind it. The channel gets the updates either way.
            if msg.get("method") != "session/update" or self.turn.is_set():
                with self.lock:
                    self.client.write(line)
                    self.client.flush()
                self.heard = time.monotonic()
            if isinstance(msg.get("result"), dict) and "stopReason" in msg["result"]:
                self.turn.clear()
            if answer and self.prompt and msg["id"] == self.prompt[0]:
                if "error" in msg:  # nothing was typed (pane gone, Herdr down): buzz-acp's retry must reach the pane
                    self.seen.forget(self.prompt[1])
                    self.turn.clear()
                self.prompt = None
            if msg.get("method") == "session/update":
                u = msg["params"]["update"]
                out = self.renderer.render(u)
                if out:
                    (self.poster.post_as_owner if u.get("sessionUpdate") == "user_message_chunk" else self.poster.post)(out)


def idle_timeout() -> float:
    """buzz-acp's --idle-timeout in seconds. buzz-acp is our parent, so its command line says."""
    try:
        with open(f"/proc/{os.getppid()}/cmdline", "rb") as f:
            argv = f.read().decode(errors="replace").split("\0")
        for i, arg in reversed(list(enumerate(argv))):
            if arg == "--idle-timeout":
                return float(argv[i + 1])
            if arg.startswith("--idle-timeout="):
                return float(arg.split("=", 1)[1])
        return float(os.environ["BUZZ_ACP_IDLE_TIMEOUT"])
    except (OSError, KeyError, ValueError, IndexError):
        return IDLE_TIMEOUT


def seen_path(pane: str) -> str:
    """<state dir>/<pane>.seen, next to the pane's mark and log (the state dir as lib/state.sh has it)."""
    state = os.environ.get("HERDR_PLUGIN_STATE_DIR") or os.path.expanduser("~/.local/state/herdr/plugins/herdr-buzz")
    session = os.environ.get("HERDR_SESSION") or "default"
    if session != "default":
        state = os.path.join(state, "sessions", session)
    os.makedirs(state, exist_ok=True)
    return os.path.join(state, pane.replace(":", "_") + ".seen")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", required=True)
    ap.add_argument("--pane", required=True)
    ap.add_argument("--tools", choices=["all", "none"], default="all")
    ap.add_argument("--raw-prompt", action="store_true", help="forward buzz-acp's prompt untouched")
    ap.add_argument("--herdr-acp", default=os.environ.get(
        "HERDR_ACP", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "herdr-acp")))
    a = ap.parse_args()
    child = subprocess.Popen([a.herdr_acp, "--pane", a.pane], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    owner = os.environ.get("BUZZ_OWNER_PUBKEY", "")  # the pane's owner: their messages arrive unlabeled
    tee = Tee(child, sys.stdout.buffer, Poster(a.channel), Renderer(tools=a.tools == "all"), owner, a.raw_prompt,
              Seen(seen_path(a.pane)), idle_timeout())
    threading.Thread(target=tee.downstream, args=(sys.stdin.buffer,), daemon=True).start()
    tee.upstream(child.stdout)
    sys.exit(child.wait())


def _selfcheck() -> None:
    import io
    import tempfile
    from types import SimpleNamespace

    p = ["[Base] You are operating inside the Buzz platform…",
         "[Context]\nScope: channel\nChannel: t (#abc)\nHint: blah\nIMPORTANT: use --reply-to x",
         "[Buzz events — 2 events]\n\n--- Event 1 (all) ---\nEvent ID: e1\nChannel: t\nKind: 9\n"
         "From: alice (npub1x, hex: " + "a0" * 32 + ")\nTime: now\nContent: hello\nthere\nTags: [[\"h\",\"abc\"]]\n\n"
         "--- Event 2 (all) ---\nFrom: bob (hex: b1)\nTime: now\nContent: run pwd\nTags: []\n"]
    alice, bob = Event("e1", "alice", "a0" * 32, "hello\nthere"), Event("", "bob", "", "run pwd")
    assert events_of(p) == [alice, bob], repr(events_of(p))
    assert render_events([alice, bob], "") == ["alice: hello\nthere\n\nbob: run pwd"]
    owner = "a0" * 32  # alice owns the pane: no label for her, label for bob
    assert render_events([alice, bob], owner) == ["hello\nthere\n\nbob: run pwd"]
    assert new_events([alice, bob], []) == [alice, bob]
    assert new_events([alice, bob], ["hello\nthere"]) == [bob]  # our echo dropped, bob kept
    assert new_events([alice, bob], ["hello\nthere", "run pwd"]) is None  # all echo: end_turn, never reaches the pane
    assert new_events([alice, bob], [], ["e1"]) == [bob]  # typed before; an event without an id is never held back
    assert new_events([alice], [], ["e1"]) is None
    assert new_events(events_of(["plain heartbeat"]), ["x"], ["e1"]) == []  # no event: forwarded unchanged
    r = Renderer(tools=True)
    assert r.render({"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Bash: pwd"}) == "▸ Bash: pwd"
    assert r.render({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}) == "✓ Bash: pwd"
    out = {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed",
           "content": [{"type": "content", "content": {"type": "text", "text": "\n".join(f"line{i}" for i in range(12))}}]}
    got = r.render(out)
    assert got.startswith("✓ Bash: pwd\n```\nline0\n") and got.endswith("line7 …\n```"), got
    assert r.render({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "failed",
                     "content": [{"type": "content", "content": {"type": "text", "text": "boom"}}]}) == "✗ Bash: pwd\n```\nboom\n```"
    assert r.render({"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "in_progress"}) is None
    assert r.render({"sessionUpdate": "agent_thought_chunk"}) is None
    assert r.render({"sessionUpdate": "agent_message_chunk", "content": {"text": "hi"}}) == "hi"
    assert r.render({"sessionUpdate": "user_message_chunk", "content": {"text": "fix it"}}) == "fix it"
    assert Renderer(tools=False).render({"sessionUpdate": "tool_call", "toolCallId": "t2", "title": "x"}) is None

    # the pipes: a fake child (BytesIO stdin/stdout) and a fake poster that only records
    class Sink(io.BytesIO):
        def close(self): pass  # downstream closes the child's stdin; keep the bytes readable
        def lines(self): return [json.loads(l) for l in self.getvalue().splitlines()]

    class FakePoster:
        def __init__(self): self.echoes, self.posts = [], []
        def post(self, text): self.posts.append(("agent", text))
        def post_as_owner(self, text): self.posts.append(("owner", text))

    def rpc(**msg): return (json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode()
    def prompt(id, blocks): return rpc(id=id, method="session/prompt", params={"sessionId": "s", "prompt": [{"type": "text", "text": b} for b in blocks]})
    def update(text): return rpc(method="session/update", params={"sessionId": "s", "update": {"sessionUpdate": "agent_message_chunk", "content": {"text": text}}})

    def tee(raw=False, seen=None):
        child = SimpleNamespace(stdin=Sink(), stdout=None)
        t = Tee(child, Sink(), FakePoster(), Renderer(), owner, raw, seen)
        return t, child.stdin, t.client
    # (a) initialize -> a session/new with id TEE_SESSION follows it to the child; heartbeat forwarded unchanged
    t, to_child, to_client = tee()
    t.downstream(io.BytesIO(rpc(id=1, method="initialize", params={}) + prompt(2, ["plain heartbeat"])))
    got = to_child.lines()
    assert [m.get("method") for m in got] == ["initialize", "session/new", "session/prompt"], got
    assert got[1]["id"] == TEE_SESSION and got[2]["params"]["prompt"][0]["text"] == "plain heartbeat", got
    assert t.turn.is_set() and to_client.getvalue() == b""
    # a real prompt is reduced (owner unlabeled), or forwarded verbatim under --raw-prompt
    t, to_child, _ = tee()
    t.downstream(io.BytesIO(prompt(3, p)))
    assert [b["text"] for b in to_child.lines()[0]["params"]["prompt"]] == ["hello\nthere\n\nbob: run pwd"], to_child.lines()
    t, to_child, _ = tee(raw=True)
    t.downstream(io.BytesIO(prompt(3, p)))
    assert [b["text"] for b in to_child.lines()[0]["params"]["prompt"]] == p
    # (c) a prompt that is only our own echo: end_turn to the client, nothing to the child, turn closed
    t, to_child, to_client = tee()
    t.poster.echoes = ["hello\nthere", "run pwd"]
    t.downstream(io.BytesIO(prompt(4, p)))
    assert to_child.getvalue() == b"" and to_client.lines() == [{"jsonrpc": "2.0", "id": 4, "result": {"stopReason": "end_turn"}}], to_client.lines()
    assert not t.turn.is_set()
    # (b) the child's answer to TEE_SESSION is swallowed; (d) updates are posted always, forwarded only during a turn
    t, _, to_client = tee()
    t.upstream(io.BytesIO(rpc(id=TEE_SESSION, result={"sessionId": "s"}) + update("between turns")))
    assert to_client.getvalue() == b"" and t.poster.posts == [("agent", "between turns")], (to_client.getvalue(), t.poster.posts)
    t.turn.set()
    t.upstream(io.BytesIO(update("in turn") + rpc(id=5, result={"stopReason": "end_turn"})))
    assert [m.get("method") for m in to_client.lines()] == ["session/update", None] and not t.turn.is_set(), to_client.lines()
    assert t.poster.posts[-1] == ("agent", "in turn")
    t.upstream(io.BytesIO(rpc(method="session/update", params={"sessionId": "s", "update": {"sessionUpdate": "user_message_chunk", "content": {"text": "typed"}}})))
    assert t.poster.posts[-1] == ("owner", "typed"), t.poster.posts

    def batch(*events):  # buzz-acp's blocks for (event id, text) messages from carol
        body = "".join(f"--- Event {n} (all) ---\nEvent ID: {i}\nChannel: t\nKind: 9\nFrom: carol (hex: c2)\nTime: now\nContent: {text}\nTags: []\n\n"
                       for n, (i, text) in enumerate(events, 1))
        return [p[0], p[1], f"[Buzz events — {len(events)} events]\n\n{body}"]

    def typed(to_child): return [m["params"]["prompt"][0]["text"] for m in to_child.lines() if m.get("method") == "session/prompt"]
    # (e) an event is typed once: buzz-acp restarts the tee and sends the batch again, and the new tee drops it
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "w1_p1.seen")
        t, to_child, _ = tee(seen=Seen(path))
        t.downstream(io.BytesIO(prompt(6, batch(("e9", "merge it")))))
        assert typed(to_child) == ["carol: merge it"] and open(path).read().split() == ["e9"]
        for retry in (7, 8):
            t, to_child, to_client = tee(seen=Seen(path))
            t.downstream(io.BytesIO(prompt(retry, batch(("e9", "merge it")))))
            assert typed(to_child) == [] and to_client.lines() == [{"jsonrpc": "2.0", "id": retry, "result": {"stopReason": "end_turn"}}], to_client.lines()
            assert not t.turn.is_set()
        # the same words in a new event are a new message; of an old and a new event only the new one is typed
        t, to_child, _ = tee(seen=Seen(path))
        t.downstream(io.BytesIO(prompt(9, batch(("e10", "merge it"))) + prompt(10, batch(("e9", "merge it"), ("e11", "and release")))))
        assert typed(to_child) == ["carol: merge it", "carol: and release"], typed(to_child)
        # the child could not type it (error answer): the event is forgotten, so buzz-acp's retry reaches the pane
        t, to_child, to_client = tee(seen=Seen(path))
        t.downstream(io.BytesIO(prompt(11, batch(("e12", "status?")))))
        t.upstream(io.BytesIO(rpc(id=11, error={"code": -32603, "message": "herdr pane send-text: pane not found"})))
        assert "e12" not in Seen(path) and not t.turn.is_set() and to_client.lines()[-1]["id"] == 11, to_client.lines()
        t, to_child, _ = tee(seen=Seen(path))
        t.downstream(io.BytesIO(prompt(12, batch(("e12", "status?")))))
        assert typed(to_child) == ["carol: status?"]
    # (f) buzz-acp's idle timer cancels a quiet turn: no Esc for the pane; the tee ends the turn and drops the child's late answer
    cancel = rpc(method="session/cancel", params={"sessionId": "s"})
    t, to_child, to_client = tee()
    t.downstream(io.BytesIO(prompt(13, batch(("e13", "build it")))))
    t.heard -= t.idle  # buzz-acp has had nothing from us for --idle-timeout seconds
    t.downstream(io.BytesIO(cancel))
    assert [m.get("method") for m in to_child.lines()] == ["session/prompt"], to_child.lines()
    assert to_client.lines() == [{"jsonrpc": "2.0", "id": 13, "result": {"stopReason": "cancelled"}}] and not t.turn.is_set(), to_client.lines()
    t.upstream(io.BytesIO(rpc(id=13, result={"stopReason": "end_turn"})))
    assert len(to_client.lines()) == 1, to_client.lines()
    # a person pressing stop in Buzz comes while the turn is live: that cancel goes through to the pane
    t, to_child, to_client = tee()
    t.downstream(io.BytesIO(prompt(14, batch(("e14", "build it"))) + cancel))
    assert [m.get("method") for m in to_child.lines()] == ["session/prompt", "session/cancel"] and to_client.getvalue() == b"", to_child.lines()
    print("tee ok")


if __name__ == "__main__":
    _selfcheck() if "--selfcheck" in sys.argv else main()
