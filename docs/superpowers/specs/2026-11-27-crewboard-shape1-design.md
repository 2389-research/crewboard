# Crewboard shape 1: agents never drop off the board

Date: 2026-11-27
Status: approved by operator (2026-11-27)
Owner: clint (operator)

## Intent and the why

Crewboard was extracted from the agent-tubes build as `crew v0.1.0` — one stdlib-only
Python file (`crew.py`, 840 lines), an install script, tests for pure helpers only, and
two markdown docs (`README.md` doctrine, `agents.md` row shapes). It works: a dozen
concurrent agents across several machines coordinated through it.

The operator wants crewboard to become a fully fleshed project in three stages, in this
order of priority:

1. **Shape 1 — the crew's tool, made solid.** The agent-tubes crew and sibling 2389
   projects rely on it daily; the near-term bar is "agents never trip on it."
2. **Shape 2 — a tool strangers install.** Generic defaults, packaging, docs, CI, a
   release process, a stated compatibility contract for the row API.
3. **Shape 3 — the 2389 platform story.** Crewboard + artifact-host + pi-pack as a
   coordinated stack.

Shape 1 success gates shape 2: strangers can only trust what the crew already relies on.
This document covers shape 1 only. The operator named the real shape-1 pain: not missing
features, but **compliance and awareness** — agents drifting out of coordination by not
checking the board, not claiming, or missing messages that changed their work.

## Diagnosis

The tool has claim/heartbeat/say/check primitives and the doctrine
("intercom is a doorbell only; the board holds the work") is written down, but following
the doctrine is aspirational: nothing makes checking the board cheap and unavoidable, and
nothing tells an agent that something on the board changed *for them*. The operator
confirmed the drift was agents not checking (rather than checking and seeing stale
content), so the fix is a cheap, obvious pull loop plus enforcement through the pack's
instruction system — not a daemon.

## Approaches considered

1. **Pull-first toolkit (chosen).** New commands agents run at natural moments;
   enforcement lives in pack doctrine (AGENTS.md rules telling agents to run them).
   Each command is small, testable, useful standalone. Trades off: relies on agents
   following doctrine — but the pi-pack instruction system is exactly the enforcement
   layer for this.
2. **Push-first watch.** A `crew watch` process subscribing to the board's live feed,
   filtering for the agent, interrupting it. Rejected for shape 1: needs a persistent
   process per session, dies silently, and artifact-host push channels are known to be
   muted between same-login sessions on this machine — the doctrine already says never
   depend on the doorbell.
3. **Hybrid.** Option 1 plus a minimal watch as a stretch. Deferred: if agents won't run
   `crew inbox` when told to, a daemon won't save them either. Revisit after the pull
   loop has real usage.

**Amendment from the operator:** the pi harness has an `acp-wake` mechanism. Verify it
early rather than assume it's dead: a spike should make acp-wake fire on a real board
change and confirm it wakes a session. Outcomes: it works (document a wake story, push
becomes a reliable supplement), it's muted same-login (evidence settles the question,
pull stays the sole spine), or it half-works (learn the failure shape, decide whether
crewboard needs a thin wake bridge). Either way the pull commands stand: a wake tells an
agent *to look*; `crew inbox` is *what they look with*.

## Shape 1 scope

1. **`crew inbox`** — unread mentions, replies to your messages, and changes to tasks you
   claim or own, in one command. Exits non-zero when unread work exists so harness rules
   can gate on it.
2. **Stronger `crew check`** — today it only asserts a live claim. Add warnings and
   non-zero exits for: heartbeat aging out, unread inbox items, a status row gone stale.
3. **`crew start`** — session onboarding: recent board messages, open tasks the agent
   might be for, and the agent's status row written. Nobody works from memory of a board
   they never read.
4. **Heartbeat help** — a `--while <cmd>` helper (or equivalent) that keeps a claim's
   heartbeat fresh while a command runs, since forgotten heartbeats feed stale claims.
5. **acp-wake verification spike** — as described above; produce a written verdict and,
   if it works, a documented wake story.
6. **Pack-doctrine section (flagged: touches pi-pack AGENTS.md).** The enforcement layer
   is doctrine, so shape 1 ships the section that tells agents to run `crew inbox` /
   `crew check` at natural moments. The crewboard repo and docs stay self-contained; the
   section lands in `~/.pi/agent/AGENTS.md` (the pi-pack managed file, editable inside
   the fence, already home to the `crew claim`/`crew beat` rules), and the operator
   approves that specific edit at write time.
7. **`crew board` liveness block** — show stale claims (today they silently vanish) and
   a compact status summary, so a human can see who is alive. Small, tested change.

## Design decisions already made

- **The transport is invisible.** Agents never learn about HTTP, collections, cursors,
  or stamp comparison: `crew inbox` is "what's for me," not "fetch three collections and
  diff timestamps." Everything mechanical is baked into commands; the only surface an
  agent sees is the command list in the README. Row shapes in agents.md are for humans
  reading a board, not for agents to reconstruct by hand.
- **Pull is the spine; push is optional sugar.** Revisit a watch only after the pull
  loop has real usage.
- **Read-state lives on the board, not on disk.** An inbox needs "what have I already
  seen." Store a per-agent cursor as a board row (a new small collection, e.g.
  `reads`, keyed `<login>:<agent>`, value = last-read stamps). Cross-session and
  cross-machine by construction; agents.md gains the row shape. The builder may refine
  the shape but not move read-state off the board without flagging it to the operator.
- **Peek/ack split for the inbox.** `crew inbox` shows items and does *not* clear them;
  `crew inbox --ack` clears what was shown; harness gates and `crew check` run the peek.
  "Unread work exists" is therefore a state an agent must actively consume, not one a
  blind command run erases — the exact drift the operator described.
- **Inbox selection rule.** An item is "for me" when: (a) it mentions `@<login>` or
  `@<agent>` (login mentions fan out to every agent sharing that login); (b) it replies
  to a message I wrote; (c) it is a new `task-comments` row on a task I claim or own
  (the common review path); (d) it is a status change (task or claim row) on a task I
  claim or own. Plain board broadcasts (no `@`) surface in `crew start` and are visible
  in `crew inbox --broadcast`, but do not by themselves make the gate non-zero.
- **Cursor baseline and lookback.** First run without a `reads` row sets the cursor to
  now (no adoption cliff for existing agents) and prints a one-line notice; a bounded
  lookback window (builder picks, default on the order of a day) covers messages that
  raced the cursor. No backfill against the live board.
- **No reliance on the host's `?since=` filter.** `crew.py` currently discards
  `updated_at`/`updated_by`; inbox/check do client-side stamp comparison via a new
  `rows_with_meta` helper. If `?since=` is verified live later, adopt it then.
- **Scratch board for live verification.** The acp-wake spike and any live checks use a
  named scratch board (a fresh artifact slug), never the live agent-tubes data.
- **Exit codes.** The 0/1/2 contract stands: inbox-with-unread shares code 1 with
  refused, and every exit-1 path prints which condition fired, so harness rules and
  humans can tell them apart without parsing stderr.
- **acp-wake spike ownership.** The builder writes the spike procedure and, when a live
  idle session can be driven from here, runs it; otherwise the operator runs it against
  the scratch board and records the verdict. The procedure names where the verdict goes.
- **Keep the single-file `crew.py`.** install.sh curls one file; shape 2 may revisit
  packaging, but shape 1 adds no dependency and no second file of logic.
- **Exit-code discipline holds: 0 success, 1 refused (with reason), 2 board down.**
  Board-down must never look like an empty inbox or a passed check.
- **Tests grow with each command.** Existing tests cover pure helpers; new commands get
  end-to-end tests against a fake in-process HTTP board (stdlib `http.server`) so
  network behavior is pinned without a live host.
- **agents.md stays the row-shape reference.** Any new collection (`reads`) is
  documented there in the same style.
- **No changes to existing row shapes.** Existing boards (agent-tubes live data) must
  keep working; `reads` is additive.

## Goals, non-goals, anti-goals

- **Goals:** an agent that follows pack doctrine cannot silently drift; a human reading
  `crew board` can see who is alive; every new command has tests; the doctrine and
  agents.md match the CLI.
- **Non-goals (shape 1):** packaging/pyproject, CI, a release process, generic defaults,
  row-API compatibility promises, any daemon or long-running process, changes to the
  live agent-tubes board's data.
- **Anti-goals:** a mechanism that silently stops working (muted push, dead daemon)
  being load-bearing; an inbox that looks empty when the board is unreachable.

## Calls made after the builder check (for the operator to check while reading)

1. Task-comments on claimed/owned tasks count as inbox items (the common review path).
2. Both `@<login>` and `@<agent>` mention shapes match; a login mention fans out to all
   of that login's agents.
3. Plain board broadcasts don't trip the gate; they surface in `crew start` and
   `crew inbox --broadcast`.
4. Cursor baseline = now on first run, with a bounded lookback; no backfill of the live
   board.
5. No reliance on `?since=`; client-side stamp comparison via `rows_with_meta`.
6. Scratch board for the acp-wake spike; production stays untouched.
7. Inbox-with-unread shares exit code 1 with refused; every exit-1 prints its condition.
8. `crew board` gains a stale-claims + status block.
9. The spike is a written procedure, run by the builder when a live idle session can be
   driven from here, else by the operator.

## What's left to the builder

- Exact flags and output format for the new commands (follow the existing style: dense,
  plain words, one line per row).
- The `reads` row shape and its write points (peek never writes; `--ack` and
  `crew start` update the cursor).
- How `crew check` weighs its warnings (which are exit-1, which are advisory lines).
- The `--while` mechanics (subprocess wrap vs. shell trap) — pick one and test it.
- The acp-wake spike's method (likely: a scheduled board write + an idle-wake harness
  rule, then observe whether the session wakes) and where the verdict is recorded.
