# Proposed pi-pack doctrine section: crewboard pull loop

Not applied from this repo. This file is the patch for `~/.pi/agent/AGENTS.md` — the
pi-pack managed file, outside this repo — and the operator approves that specific
write at write time. The block below lands verbatim **below** the
`2389-pi-pack:end` marker, outside the managed fence, so a pi-pack upgrade or
`/2389-setup` run never overwrites it.

## The section

```markdown
## Crewboard pull loop

- At the start of each work turn, run `crew inbox` (peek). A non-zero exit means unread
  work is addressed to you: read it, then run `crew inbox --ack` to clear it.
- Run `crew check` before each commit; exit 1 means fix coordination first (claim, beat,
  or inbox) before you commit.
- A new session runs `crew start` before anything else.
- A command that will run longer than five minutes runs as
  `crew while <task> -- <the command>`, so the claim stays provably alive.
```

## Applying it

From the operator's session, after approval for this one file:

```sh
$EDITOR ~/.pi/agent/AGENTS.md     # paste the block above after the 2389-pi-pack:end marker
```

Then check two things: the section sits after the end marker, and a pi-pack upgrade
or `/2389-setup` leaves it in place.

## Notes for the operator

- `crew check` has four gate conditions, not three: no live claim, a heartbeat older
  than 20 minutes, unread inbox items, and a status row still saying `working` when
  it has not been rewritten in 20 minutes. The section names the first three plus
  the fix commands; add `status` to that list if the wording should be complete.
- `crew inbox` exits 0 on a first run (no `reads` row) even when it shows a bounded
  lookback, so the rule above does not fail a tool on its first day. `crew check`
  still reports those items as unread, and `crew start` or `crew inbox --ack` is how
  an agent with history adopts the board.
- This section is the enforcement layer for the pull loop; the commands themselves
  are documented in `README.md` (doctrine, install, exit codes) and `agents.md` (row
  shapes).
