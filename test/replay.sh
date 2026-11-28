#!/usr/bin/env bash
# End-to-end check that one Buzz event is typed once, with the real buzz-acp and relay and a
# recorded fake pane that never ends a turn (test/fake_pane_agent.py). No Herdr pane is touched.
#   test/replay.sh <channel-id>     about 6 minutes; exit 0 when each event was typed once, no Esc
# Needs two identities in ~/.config/buzz-acp/agents/ that are members of a private test channel:
# REPLAY_AGENT (default herdr-test) runs the bridge, REPLAY_SENDER (default herdr-acp-test) posts.
#   buzz channels create --name replay --type stream --visibility private --ttl 3600   (as the agent)
#   buzz channels add-member --channel <id> --pubkey <the sender's BUZZ_PUBLIC_KEY> --role member
# REPLAY_TEE=<path> runs another tee.py: the one before 2026-11-28 types one event 3 times, 3 Esc.
# REPLAY_W1 and REPLAY_W2 (seconds, default 170 and 150) are the waits after the first and the
# last message; REPLAY_IDLE (default 6) is buzz-acp's idle timeout.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
ch=${1:?channel id}; agent=${REPLAY_AGENT:-herdr-test}; sender=${REPLAY_SENDER:-herdr-acp-test}
tee=${REPLAY_TEE:-$here/tee.py}; idle=${REPLAY_IDLE:-6}; cfg=$HOME/.config/buzz-acp/agents
state=$(mktemp -d); pid=""; trap 'kill "$pid" 2>/dev/null || true; rm -rf "$state"' EXIT
( set -a; . "$cfg/$agent.env"; set +a
  export NO_COLOR=1 RUST_LOG_STYLE=never HERDR_ACP="$here/test/fake_pane_agent.py" \
         FAKE_PANE_FILE="$state/pane.jsonl" HERDR_PLUGIN_STATE_DIR="$state"
  unset HERDR_SESSION BUZZ_OWNER_NSEC BUZZ_OWNER_PUBKEY; cd "$state"
  # the flags of bin/herdr-buzz, with a short idle timeout
  exec buzz-acp --agent-command python3 --agent-args="$tee,--channel,$ch,--pane,wREPLAY:p1" \
    --channels "$ch" --subscribe all --kinds 9 --no-mention-filter --relay-observer \
    --idle-timeout "$idle" --multiple-event-handling queue --respond-to anyone ) >"$state/bridge.log" 2>&1 &
pid=$!
say() { ( set -a; . "$cfg/$sender.env"; set +a; printf '%s' "$1" | buzz messages send --channel "$ch" --content - >/dev/null ); }
sleep 10; say "replay 1: one message, sent once"
sleep "${REPLAY_W1:-170}"; say "replay 2: same words, two messages"; sleep 4; say "replay 2: same words, two messages"
sleep "${REPLAY_W2:-150}"
count() { grep -c "$1" "$2" 2>/dev/null || true; }
typed=$(count '"kind": "typed"' "$state/pane.jsonl"); esc=$(count '"kind": "ESC"' "$state/pane.jsonl")
[ -f "$state/pane.jsonl" ] && python3 -c 'import json,sys; [print(" ", r["t"], r["kind"], r["text"][:70]) for r in map(json.loads, open(sys.argv[1]))]' "$state/pane.jsonl"
grep -E '^tee: ' "$state/bridge.log" | sort | uniq -c || true
echo "typed=${typed:-0} (want 3) esc=${esc:-0} (want 0) idle timeouts=$(count 'idle timeout' "$state/bridge.log")"
[ "$typed" = 3 ] && [ "$esc" = 0 ] || { echo "--- bridge log"; tail -n 25 "$state/bridge.log"; exit 1; }
