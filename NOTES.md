# NOTES (herdr-buzz)

## Decisions
- **The pane agent is oblivious** (2026-09-13). It gets no Buzz key, no footer, no
  instructions, and burns no tokens on Buzz. `tee.py` sits on the stdio pipe between buzz-acp and
  herdr-acp: it strips buzz-acp's prompt down to `who: message`, and posts tool calls
  (`▸ Bash: pwd` / `✓ Bash: pwd`) and the final assistant text to the channel as the agent.
  Templates are module-level strings in tee.py; `--tools none` posts only the reply;
  `--raw-prompt` forwards buzz-acp's prompt untouched.
- **Everything in the pane mirrors to the channel** (2026-09-13): `⌨ <text>` when a human types in
  the pane, every assistant text block as it appears, `▸`/`✓`/`✗` per tool call. Verified both
  directions on the real relay. buzz-acp accepts updates between turns without complaint.
- **Pane input posts as the pane's owner** (2026-09-13). `user_message_chunk` is sent with `BUZZ_OWNER_NSEC`
  (no auth tag) so it reads as a message from the pane's owner, not from the agent. Buzz then hands
  that message back to the bridge as a prompt; the tee recognises its own recent owner posts and
  answers `end_turn` without touching the pane (`new_events`).
- **The tee opens a session at startup** (`session/new`, id `tee-session`) because buzz-acp only
  opens one on the first channel message; without it nothing typed in the pane is mirrored until
  someone posts in Buzz. herdr-acp restarts its tail under buzz-acp's real session when it comes.
- **buzz-acp reads the agent's stdout only while a prompt is in flight** (found 2026-09-16 when the
  support bridge went silent). Between turns the pipe filled (64 KB), the tee blocked on write,
  herdr-acp blocked behind it, and the next Buzz prompt sat unanswered. The tee now forwards
  `session/update` upstream only between a `session/prompt` and its response; between turns it
  posts to the channel and drops the upstream copy. Tool results are no longer duplicated in
  `rawOutput` (buzz-acp's observer frames hit NIP-44's 64 KB limit).
- A Codex started by the Codex desktop harness runs inside `tmux -L codex-account-<pid>`; Herdr
  can't see it. herdr-acp follows the tmux socket to the pane process (transport.process()).
- buzz-acp still sees the full ACP stream during turns, so typing indicator and observer feed are unchanged.
- Caveat: a Claude session that previously received Buzz instructions keeps replying itself
  from memory. Start a fresh session when switching a pane to the tee.

- **No bridge pane, no decoration** (2026-09-18). The bridge is a background process group per pane
  (`setsid`; pid file + log in `HERDR_PLUGIN_STATE_DIR`). `prefix+y` opens a popup (plugin pane,
  placement `popup`) for the focused pane with status, log tail and controls; the action relays the
  focused pane id through `menu.target` because a plugin pane gets no target pane of its own.
  A `pane.closed` event detaches. The sidebar decoration was dropped: it did not render for Josh.
- **`bridge status` is the only interface** (2026-10-09). herdr-buzz and rostr must each run without
  the other; rostr read the pid files and the bridge's cmdline, so moving a file could make it think a
  channel was detached by hand and remove it. `status` now says `died` (record left, process gone)
  apart from `detached` (never attached, or `bridge detach`), and reports the agent/channel attach
  actually started (`<pane>.info`), so a supervisor needs nothing else.
- **State is per herdr session** (2026-10-09). Herdr gives every session the same
  `HERDR_PLUGIN_STATE_DIR`, and pane ids repeat across sessions (each numbers its own workspaces), so
  closing `w42:p3` in presage would stop default's `w42:p3` bridge, and attach in one session refused
  because of the other's (no collision had happened yet). `lib/state.sh` puts a named session
  (`HERDR_SESSION`) in `sessions/<name>/`; the default session has no `HERDR_SESSION` and stays at the
  top, so its records did not move. Shipped after rostr read only `bridge status`; presage's live
  `w33_p1` was hardlinked into `sessions/presage/` before the switch and unlinked after, so no reader
  ever saw it missing (a missing record reads as `detached`, which a supervisor takes as a hand stop).
- **The mark records the bridge's start time** (2026-10-09). `alive` was `kill -0` on the pid, so
  after a reboot a reused pid read as attached and `detach` would TERM/KILL that unrelated process
  group. Line 2 of the mark is `ps -o lstart=` at attach; a mismatch reads as `died`. A record
  lookup that fails (other session, closed workspace) no longer makes `status` exit non-zero.
- **A Buzz event is typed into the pane once, and buzz-acp's idle timer presses no Esc**
  (2026-11-28, CIO-224). buzz-acp takes `--idle-timeout` seconds without a line from the agent for
  a hung turn: it sends `session/cancel`, restarts the agent command and sends the same batch
  again, up to 10 times (`MAX_RETRIES`, not configurable). herdr-acp presses Esc on a cancel and
  types every prompt it is given. So one message to the CTO was typed 11 times: the installed
  herdr-acp ends a turn only when Herdr reports the pane idle, and Herdr reports an omp pane as
  working while one of its background jobs runs. On 2026-11-27 a timeout's Esc aborted a CTO turn
  that was only quiet. The tee now keeps the ids of typed events in `<pane>.seen` (state dir, last
  500) and answers a batch with nothing new in it itself. It forgets an id when herdr-acp answers
  the prompt with an error, so typing that failed is retried. A `session/cancel` that arrives
  after `--idle-timeout` seconds of silence is the timer, and the tee answers it (`cancelled`)
  without passing it on; one that arrives sooner is a person's stop from Buzz and goes through.
  The stall itself is still there: such a turn costs one timeout and one restart of the bridge
  child, and later messages wait for it. herdr-acp's main branch ends turns from the transcript
  and would remove the stall. The venv still holds the 2026-10-01 build of an unmerged branch
  (`fbff314d`); main also changes how pane dialogs are handled, so it needs a test with the bridge
  before `scripts/install.sh` is run again. Checks: `python3 tee.py --selfcheck` (cases e and f),
  and `test/replay.sh <channel>` against the real buzz-acp and relay with a recorded fake pane.

## Buzz UI facts (learned the hard way)
- "View activity" (owner-only tool-call/thought transcript) only appears on members whose channel
  role is `bot`. A key that *creates* a channel is `owner`, and cannot change its own role
  (`missing p tag`); another admin/owner must set it: `buzz channels add-member --pubkey <agent> --role bot`.
- Channels created by an agent key are invisible to the owner until the owner is added as a member.

- **Tool calls / thoughts in Buzz Desktop** show in the per-agent session panel (click the agent in a
  channel), fed by relay observer frames (kind 24200, encrypted to the owner). Two prerequisites:
  1. buzz-acp `--relay-observer` (the launcher passes it).
  2. The agent key's kind:0 profile must carry a NIP-OA `auth` tag signed by the owner's key.
     That is what turns "owner unavailable" into "managed by <owner>" AND what makes the desktop ingest
     the observer frames (`ownerByPubkey == me`). Only Buzz Desktop's create-agent flow mints one;
     no CLI does. Managed agents' `auth_tag` lives in
     `~/.local/share/xyz.block.buzz.app/agents/managed-agents.json`, the nsec in the OS keyring.
     Decision (2026-09-01): no desktop involved. The owner's nsec lives in `owner.env` and
     `mint.py` signs the tag itself (BIP-340 in stdlib Python, checked against the NIP-OA test
     vector).

