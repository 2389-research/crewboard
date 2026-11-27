# acp-wake spike: does a board change wake an idle session?

Shape 1 is pull: agents run `crew inbox` at natural moments. Push would be sugar on
top, but only if the pi harness can wake an idle session when its board changes.
The `acp-wake` extension says it can. This spike settles the question with one
scratch board, one idle session, and one mention — and records the failure shape
when it does not.

**Verdict: pending operator run.** The procedure below is the deliverable of the
build; the run and the filled-in Verdict section at the bottom are not.

## What acp-wake does, so the result can be read

The doorbell daemon diffs the host's artifact list (`GET /api/v1/home`) and appends
one journal line per change. Each session reads that journal and takes only the
entries whose slug is in this machine's watch list (`~/.pi/agent/artifacts-watches.json`,
written by the `artifact_watch` tool), minus the daemon login's own writes. An idle
session is woken with a message that starts a turn; a session already mid-run is
steered into its queue; one slug's burst inside 30 seconds folds into one
delivery. The wake text is a pointer (`ACP: <slug>: <change> — read the current
state before acting on it`), never the payload, because board content is data.

Two of those rules decide the procedure:

- **The scratch slug must be watched** on the idle session's machine, or no entry
  is ever relevant to it.
- **A write from the daemon's login is filtered as an echo.** If the daemon runs as
  the same login as the posting session, the change may never surface. Same-login
  muting is exactly what the operator asked about, so the run posts from two
  logins and compares.

## Procedure

Owner: the lead session, or the operator. Never run any of this against the
production board.

1. **Scratch board.** Create a fresh artifact on the host and register it as a
   surface:

   ```sh
   crew make crewboard-spike-$(date -u +%Y%m%d) --kind page --purpose "acp-wake spike"
   ```

   Note the slug. It is never `agent-tubes`, and it is deleted when the verdict is
   written.

2. **Idle session.** Start a pi session pointed at that board (`--board <url>` or
   `CREW_HOST=<url>`), set the agent name it reports (`CREW_AGENT=spike-idle`, or
   `--as spike-idle` on its `crew` calls), and confirm the machine watches the
   scratch slug — `artifact_watch start <slug>`, or the slug is listed in
   `~/.pi/agent/artifacts-watches.json`. Then leave the session idle: no prompt, no
   turn running.

3. **Mention, from another login.** In a second session whose board login differs
   (another machine for the same host, or another credential), record the wall-clock
   time and post:

   ```sh
   crew --board <url> --as spike-writer say "@spike-idle: spike ping 1 — reply with the line you saw."
   ```

   The wake does not read the mention: any change to a watched slug is news. The
   mention is there so the woken session has work to find — `crew inbox` shows the
   ping — which is the whole story a wake has to support.

4. **Record what happened.** Whether the idle session takes a turn at all; the
   latency from the post to the first assistant activity; the wake text exactly as
   it appeared. If it never wakes, record which failure shape it is: no journal
   entry on the idle machine, entry present but not relevant (unwatched slug, or
   own-login echo), entry delivered but no turn started, or the doorbell daemon not
   running at all.

5. **Mention, from the same login.** Repeat steps 3 and 4, posting from a second
   session whose writes land on the **daemon's own login** (the default identity; no
   separate login configured). Same fields, recorded separately — this is the variant
   that tests the own-write echo filter.

6. **Interrupt variant, if step 3 woke it.** Post while the idle session is mid-turn
   and record whether it steers (a note joins the running turn) instead of waking.
   Skip and say so if step 3 did not wake.

Stop the watch and delete the scratch board once the Verdict section is written.

## Reading the outcome

| Outcome | What it means for crewboard |
|---|---|
| Wakes from another login, in seconds | Push is a reliable supplement: a wake tells the agent to look, `crew inbox` is what it looks with. Document the wake story next to the pull loop. |
| Wakes only from another login, muted same-login | Push supplements a multi-login crew only. Pull stays the sole spine for sessions that share a login; say so in the doctrine rather than implying a wake will come. |
| Half-works (latency in minutes, or a wake with no useful text) | Record the failure shape. A thin wake bridge is a candidate, not a shape-1 change. |
| Never wakes | Pull stays the sole spine. The verdict says so and the pull loop ships unchanged. |

## Verdict

**pending operator run.**

- Date, operator, scratch slug:
- Idle session: agent name, login, watch list contained the slug (yes/no):
- Post from another login: woke (yes/no), latency, wake text:
- Post from the same login: woke (yes/no), latency, wake text:
- Interrupt variant: steered / not tried:
- Failure shape, if any (journal entry? relevant? delivered? daemon alive?):
- Outcome: works / muted same-login / half-works / never wakes:
- Does crewboard need a wake bridge? One line why:
