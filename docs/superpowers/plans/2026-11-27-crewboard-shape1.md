# Crewboard Shape 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make checking the board cheap and unavoidable — `crew inbox` (peek/ack), a stronger `crew check`, `crew start`, a heartbeat wrapper, `crew board` liveness, and the acp-wake spike — so an agent that follows doctrine cannot silently drift.

**Architecture:** All logic stays in the single stdlib-only `crew.py` (design decision). A new `fakeboard.py` (test-only, stdlib `http.server`) serves the row API in-process so new commands get end-to-end tests without a live host. Read-state is a board row in a new additive `reads` collection; selection is client-side stamp comparison via a new `rows_with_meta` helper.

**Tech Stack:** Python 3.10+ stdlib only (urllib, http.server, argparse). Tests are plain asserts with the existing `test_*`-function runner in `test_crew.py` (also pytest-compatible).

**Spec:** `docs/superpowers/specs/2026-11-27-crewboard-shape1-design.md`

## Global Constraints

- Single-file CLI: all command logic in `crew.py`; no dependencies beyond the stdlib (spec: "no dependency and no second file of logic"; `fakeboard.py` is test tooling, not shipped logic).
- Exit codes: 0 success, 1 refused/unread (message says which condition fired, always), 2 board down (`BoardUnreachable` → `unreachable_message`). Board-down must never read as empty or pass.
- Existing row shapes never change; `reads` is additive; the live agent-tubes board is never written by tests or the spike.
- Peek never writes: `crew inbox` without `--ack` performs no PUT. Only `--ack` and `crew start` write the `reads` row.
- Board row keys for messages/comments sort by time (`<stamp>.<rand>`); timestamps are UTC ISO (`...Z`); `parse_iso`/`age_minutes` are the only way to read them (no mktime).
- Output style: dense, plain words, one line per row, section headers like the existing `CLAIMS (live)` / `OPEN TASKS`.
- Every test restores module state it mutates (`crew.set_board()` in a `finally`) — the existing tests are the pattern.
- `make test` stays the single verification entry point; new test files are added to it.

## Review Focus

1. **Board down during inbox/check** — an unreachable board must exit 2 with the board-down message, never 0 "nothing for you" or 1. Test: `test_inbox_board_down_is_exit_2_not_empty` (Task 5), `test_check_board_down_is_exit_2` (Task 7).
2. **A stamp the host wrote with nanoseconds or junk** — `row_stamp` must fall back sanely (unparseable → treated as old, not as new). Test: `test_row_stamp_tolerates_nanoseconds_and_junk` (Task 3).
3. **A heartbeating claim must not flood the inbox** — claim-row rewrites happen on every beat, so claim rows are excluded from change detection; only task-row changes count. Test: `test_inbox_ignores_heartbeat_only_claim_rewrites` (Task 5).
4. **Mention boundaries** — `@worker-ops2` must not match `@worker-ops21`; logins containing `@` (`@clint@example.com`) must still match. Test: `test_mentions_me_respects_boundaries` (Task 4).
5. **A blind `crew inbox` run must not erase unread state** — peek writes nothing; only `--ack` moves the cursor. Test: `test_peek_does_not_write_the_reads_row` (Task 6).

---

### Task 1: The fake board (test harness)

**Files:**
- Create: `fakeboard.py`
- Modify: `Makefile` (add `fakeboard` usage is not needed; only test wiring later)
- Test: `test_crew.py` (new tests at the bottom, before `main()`)

**Interfaces:**
- Produces: `fakeboard.FakeBoard` with `start()`, `stop()`, `url` (property, `http://127.0.0.1:<port>`), `put(collection, key, value, updated_by="tester", stamp=None)`, `delete(collection, key)`, `rows(collection)` — an in-memory dict store; every write stamps `updated_at` (ISO, or the passed `stamp`) and `updated_by`. Serves `GET /api/v1/whoami` → `{"account": "clint@example.com"}` and `GET/PUT/DELETE /api/v1/artifacts/<slug>/data/<collection>[/<key>]` with the same JSON shapes as the host (missing single-row GET/DELETE → 404).

- [ ] **Step 1: Write the failing test**

```python
def test_fake_board_serves_the_row_api_end_to_end():
    board = fakeboard.FakeBoard()
    board.start()
    try:
        crew.set_board(board.url)
        assert crew.login() == "clint@example.com"
        crew.put("board", "20261127T000000000Z.aaaa", {"agent": "cat", "text": "hi", "created_at": "2026-11-27T00:00:00Z"})
        assert crew.rows("board")["20261127T000000000Z.aaaa"]["text"] == "hi"
        crew.delete("board", "20261127T000000000Z.aaaa")
        assert crew.rows("board") == {}
    finally:
        board.stop()
        crew.set_board()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 test_crew.py` — Expected: FAIL, `ModuleNotFoundError: fakeboard` (add `import fakeboard` beside `import crew`).

- [ ] **Step 3: Implement `FakeBoard` in `fakeboard.py`**

`http.server.ThreadingHTTPServer` + a `BaseHTTPRequestHandler` reading the in-memory store; `put()` must be callable from the test thread while the server runs (shared dict, GIL-safe for tests). `url` is `http://127.0.0.1:{port}` from the server's bound socket.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 test_crew.py` — Expected: PASS (all tests, old and new).

- [ ] **Step 5: Commit**

```bash
git add fakeboard.py test_crew.py
git commit -m "test: in-process fake board for end-to-end CLI tests"
```

---

### Task 2: Rows with metadata + the read cursor

**Files:**
- Modify: `crew.py` (helpers after `rows()`; `LOOKBACK_S` beside `CLAIM_TTL_S`)
- Test: `test_crew.py`

**Interfaces:**
- Produces:
  - `rows_with_meta(collection: str) -> dict[str, dict]` — key → `{"value": dict, "updated_at": str, "updated_by": str}`; raises `BoardUnreachable`.
  - `row_stamp(value: dict, meta: dict) -> str` — author-intent `created_at` for board/task-comments rows when present, else the host's `meta["updated_at"]`; `""` when neither parses.
  - `LOOKBACK_S = 24 * 3600`.
  - `read_cursor(me: str, who: str) -> tuple[str, bool]` — reads the `reads` row keyed `f"{who}:{me}"`; returns `(cursor_iso, baseline)` where `baseline` is True when no row exists (cursor = now).
  - `ack_cursor(me: str, who: str) -> None` — PUTs the `reads` row `{"agent": me, "login": who, "cursor": now_iso()}` (preserving an existing row's other fields).

- [ ] **Step 1: Write the failing tests**

```python
def test_rows_with_meta_carries_the_host_stamps():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t"}, updated_by="clint@example.com", stamp="2026-11-27T10:00:00Z")
        meta = crew.rows_with_meta("tasks")["ops2"]
        assert meta["value"]["title"] == "t" and meta["updated_at"] == "2026-11-27T10:00:00Z"
        assert meta["updated_by"] == "clint@example.com"
    finally:
        board.stop(); crew.set_board()

def test_row_stamp_prefers_created_at_for_messages_and_falls_back_to_updated_at():
    assert crew.row_stamp({"created_at": "2026-11-27T00:00:00Z"}, {"updated_at": "2026-11-27T09:00:00Z"}) == "2026-11-27T00:00:00Z"
    assert crew.row_stamp({}, {"updated_at": "2026-11-27T09:00:00Z"}) == "2026-11-27T09:00:00Z"
    assert crew.row_stamp({}, {}) == ""

def test_row_stamp_tolerates_nanoseconds_and_junk():
    assert crew.row_stamp({"created_at": "2026-11-27T00:00:00.605888766Z"}, {}) != ""
    assert crew.row_stamp({"created_at": "junk"}, {"updated_at": "also junk"}) == ""

def test_read_cursor_is_baseline_now_when_no_row_and_ack_moves_it():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        cursor, baseline = crew.read_cursor("cat", "clint@example.com")
        assert baseline and abs(crew.parse_iso(cursor) - time.time()) < 60
        crew.ack_cursor("cat", "clint@example.com")
        cursor2, baseline2 = crew.read_cursor("cat", "clint@example.com")
        assert not baseline2 and crew.parse_iso(cursor2) >= crew.parse_iso(cursor) - 1
        assert crew.rows("reads")["clint@example.com:cat"]["agent"] == "cat"
    finally:
        board.stop(); crew.set_board()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 test_crew.py` — Expected: FAIL, missing attributes.

- [ ] **Step 3: Implement the four helpers in `crew.py`**

`rows_with_meta` is the same GET as `rows()` keeping `item.get("updated_at", "")` / `item.get("updated_by", "")`. `row_stamp` prefers `created_at` only for the message collections (`board`, `task-comments`) — pass the collection or decide by value shape: a row with `created_at` and no `status` field is a message. Simpler pinned rule: prefer `value.get("created_at")` when it parses, else `meta["updated_at"]` when it parses, else `""`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: rows_with_meta + board-resident read cursor (reads collection)"
```

---

### Task 3: Mention matching

**Files:**
- Modify: `crew.py` (helper near `agent_name()`)
- Test: `test_crew.py`

**Interfaces:**
- Produces: `mentions_me(text: str, me: str, who: str) -> bool` — True when the text names `@<me>` or `@<who>` at a word boundary (a login mention fans out to every agent sharing that login, because matching is per-text).

- [ ] **Step 1: Write the failing test**

```python
def test_mentions_me_respects_boundaries():
    me, who = "worker-ops2", "clint@example.com"
    assert crew.mentions_me("ping @worker-ops2 please", me, who)
    assert crew.mentions_me("@clint@example.com see the doc", me, who)   # login mention fans out
    assert not crew.mentions_me("ping @worker-ops21 instead", me, who)   # boundary, not substring
    assert not crew.mentions_me("no mentions here", me, who)
    assert not crew.mentions_me("", me, who)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 test_crew.py` — Expected: FAIL, `AttributeError`.

- [ ] **Step 3: Implement `mentions_me` in `crew.py`**

One regex per target: `rf"@{re.escape(target)}(?![a-z0-9_.-])"` — the negative lookahead is the boundary (a trailing `\b` fails after `.com`). Search for `@{me}` and `@{who}`; either match → True.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: mention matching for inbox selection (@agent and @login)"
```

---

### Task 4: Inbox selection

**Files:**
- Modify: `crew.py` (selection helper near `say_on()`)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: `rows_with_meta`, `row_stamp`, `mentions_me`, `read_cursor` (Tasks 2–3).
- Produces: `inbox_items(me: str, who: str, cursor: str, baseline: bool, include_broadcast: bool = False) -> list[dict]` — items `{"kind", "collection", "key", "stamp", "task", "text"}` sorted by stamp ascending, where kind is one of `"mention"`, `"reply"`, `"comment"`, `"task-change"`, `"broadcast"`. Selection rule (spec):
  - board rows and task-comments rows whose `mentions_me` is True → `"mention"`;
  - board rows with `reply_to` naming a board key whose row's `agent` == me → `"reply"`;
  - task-comments rows on a task I claim (live claim, `agent` == me) or own (`owner` == who, or `owner` == `f"{who}:{me}"`) → `"comment"`;
  - task rows updated after the cursor that I claim or own → `"task-change"` (claim rows are never diffed — heartbeats rewrite them constantly; this narrows the spec's "(task or claim row)" and is the pinned call);
  - board rows with no mention → `"broadcast"` only when `include_broadcast`.
  - Unread = `stamp > cursor`; when `baseline`, the window `stamp > now - LOOKBACK_S` applies instead (bounded backlog).

- [ ] **Step 1: Write the failing test**

```python
def test_inbox_selection_finds_mentions_comments_and_task_changes():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"},
                  stamp="2026-11-27T10:00:00Z")
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": "2026-11-27T10:00:00Z"}, stamp="2026-11-27T10:00:00Z")
        board.put("board", "20261127T100100000Z.aaaa",
                  {"agent": "boss", "text": "cat: ping @worker-ops2", "created_at": "2026-11-27T10:01:00Z"})
        board.put("task-comments", "ops2.20261127T100200000Z.bbbb",
                  {"task": "ops2", "agent": "reviewer", "text": "looks wrong", "created_at": "2026-11-27T10:02:00Z"})
        board.put("board", "20261127T100300000Z.cccc",
                  {"agent": "boss", "text": "general news", "created_at": "2026-11-27T10:03:00Z"})
        items = crew.inbox_items("cat", "clint@example.com", "2026-11-27T09:00:00Z", baseline=False)
        kinds = [(i["kind"], i["task"] or i["collection"]) for i in items]
        assert ("mention", "board") in kinds and ("comment", "ops2") in kinds, kinds
        assert ("task-change", "ops2") in kinds, kinds            # task row rewritten at 10:00 > cursor
        assert all(i["kind"] != "broadcast" for i in items), kinds  # plain message stays out
        assert [i["stamp"] for i in items] == sorted(i["stamp"] for i in items)
    finally:
        board.stop(); crew.set_board()

def test_inbox_ignores_heartbeat_only_claim_rewrites():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": "2026-11-27T11:00:00Z"}, stamp="2026-11-27T11:00:00Z")
        items = crew.inbox_items("cat", "clint@example.com", "2026-11-27T09:00:00Z", baseline=False)
        assert items == [], items
    finally:
        board.stop(); crew.set_board()

def test_inbox_baseline_shows_only_the_lookback_window():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 24 * 3600))
        board.put("board", "20261124T000000000Z.aaaa", {"agent": "boss", "text": "@cat old", "created_at": old})
        items = crew.inbox_items("cat", "clint@example.com", "", baseline=True)
        assert items == [], items  # three days old is outside the 24h baseline window
    finally:
        board.stop(); crew.set_board()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 test_crew.py` — Expected: FAIL, missing attribute.

- [ ] **Step 3: Implement `inbox_items` in `crew.py`**

Scan `board`, `task-comments`, `tasks`, `claims` (claims only to learn which tasks are mine). Filter each candidate by stamp vs. cursor (or lookback when baseline); build items; sort.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: inbox selection rule (mentions, replies, comments, task changes)"
```

---

### Task 5: `crew inbox` (peek, ack, broadcast, exit codes)

**Files:**
- Modify: `crew.py` (`cmd_inbox`, parser entry, docstring synopsis)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: `inbox_items`, `read_cursor`, `ack_cursor`.
- Produces: `cmd_inbox(args) -> int` — prints one line per item (`kind task stamp agent text`), `N unread items` summary; exits 1 when items exist and not baseline; `--ack` prints then calls `ack_cursor` and exits 0; `--broadcast` adds plain board messages; board down → `BoardUnreachable` (exit 2 via `main()`). Parser: `crew inbox [--ack] [--broadcast]`.

- [ ] **Step 1: Write the failing tests**

```python
def run_crew(argv, board):
    """Run crew.main() against the fake board, capturing output and exit code.
    Returns (code, stdout, stderr). Defined once, reused by every later task."""
    crew.set_board(board.url)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            crew.main(argv)
    except SystemExit as e:
        code = e.code or 0
    return code, out.getvalue(), err.getvalue()

def test_inbox_peek_exits_1_and_does_not_write_the_reads_row():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("board", "20261127T100100000Z.aaaa",
                  {"agent": "boss", "text": "@cat hello", "created_at": "2026-11-27T10:01:00Z"})
        crew.ack_cursor("cat", "clint@example.com")            # set a past cursor
        board.put("board", "20261127T110000000Z.bbbb",
                  {"agent": "boss", "text": "@cat again", "created_at": "2026-11-27T11:00:00Z"})
        code, out, err = run_crew(["inbox", "--as", "cat"], board)
        assert code == 1 and "unread" in out and "@cat again" in out, (code, out, err)
        assert crew.rows("reads").get("clint@example.com:cat", {}).get("cursor", "") != "2026-11-27T11:00:00Z"
    finally:
        board.stop(); crew.set_board()

def test_inbox_ack_clears_and_exits_zero_after():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("board", "20261127T110000000Z.bbbb",
                  {"agent": "boss", "text": "@cat again", "created_at": "2026-11-27T11:00:00Z"})
        code, out, err = run_crew(["inbox", "--ack", "--as", "cat"], board)
        assert code == 0 and "@cat again" in out
        code2, out2, err2 = run_crew(["inbox", "--as", "cat"], board)
        assert code2 == 0 and "no unread" in out2.lower(), (code2, out2)
    finally:
        board.stop(); crew.set_board()

def test_inbox_board_down_is_exit_2_not_empty():
    crew.set_board("https://127.0.0.1:9/")   # nothing listens there
    out = io.StringIO(); err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            crew.main(["inbox", "--as", "cat"])
    except SystemExit as e:
        assert e.code == 2, e.code
        assert "unreachable" in err.getvalue().lower(), err.getvalue()
    finally:
        crew.set_board()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 test_crew.py` — Expected: FAIL (argparse refuses `inbox`).

- [ ] **Step 3: Implement `cmd_inbox` and the parser entry in `crew.py`**

Empty inbox prints `no unread items for <me>` and (when baseline) a one-line notice: `first run: inbox baseline set to now; older mentions are not tracked`. The `--ack` write happens after printing, so the output is on stdout before any state change.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: inbox peek/ack with exit-code gating"
```

---

### Task 6: `crew start` (onboarding)

**Files:**
- Modify: `crew.py` (`cmd_start`, parser entry)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: `rows`, `read_cursor`, `ack_cursor`, `inbox_items(baseline=True)`.
- Produces: `cmd_start(args) -> int` — prints: recent board messages (last 8, same rendering as `cmd_board`'s LATEST MESSAGES), open tasks with no owner and no live claim (sorted by priority, one line each), then writes the status row (`state: "working"`, `doing: "joined; reading the board"`) and seeds the `reads` row (`ack_cursor`). Exits 0; board down → 2. Parser: `crew start`.

- [ ] **Step 1: Write the failing test**

```python
def test_start_shows_the_board_seeds_reads_and_writes_status():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "opn1", {"title": "free work", "owner": "", "status": "backlog", "priority": 1})
        board.put("tasks", "tkn2", {"title": "taken work", "owner": "clint@example.com:other", "status": "doing", "priority": 1})
        code, out, err = run_crew(["start", "--as", "newbie"], board)
        assert code == 0 and "free work" in out and "taken work" not in out, out
        assert crew.rows("status")["clint@example.com:newbie"]["state"] == "working"
        _, baseline = crew.read_cursor("newbie", "clint@example.com")
        assert not baseline, "start must seed the reads row"
    finally:
        board.stop(); crew.set_board()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 test_crew.py` — Expected: FAIL (argparse refuses `start`).

- [ ] **Step 3: Implement `cmd_start` and the parser entry in `crew.py`**

Reuse the message-rendering lines by extracting a small `print_messages(board_rows, count)` helper from `cmd_board` (Task 8 reuses it too).

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: session onboarding via crew start"
```

---

### Task 7: `crew check` upgrade + the missing `make crew-check`

**Files:**
- Modify: `crew.py` (`cmd_check`)
- Modify: `Makefile` (add the `crew-check` target the docs already promise)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: `inbox_items`, `read_cursor`, `rows_with_meta` (status staleness).
- Produces: `cmd_check(args) -> int` — keeps the existing live-claim and heartbeat-older-than-20m checks; adds two exit-1 conditions, each printed explicitly: unread inbox items (`crew: N unread inbox items — run crew inbox`), and a status row in state `working` whose host stamp is older than 20 minutes. First failure returns 1 immediately (existing pattern); board down propagates as 2.

- [ ] **Step 1: Write the failing tests**

```python
def test_check_fails_on_unread_inbox_items():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": crew.now_iso()})
        board.put("board", "20261127T110000000Z.bbbb",
                  {"agent": "boss", "text": "@cat come here", "created_at": crew.now_iso()})
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 1 and "unread" in err, (code, out, err)
    finally:
        board.stop(); crew.set_board()

def test_check_passes_clean_and_reports_board_down_as_2():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 1 and "no live claim" in out, (code, out)  # idle agent: 1 with the reason
        crew.set_board("https://127.0.0.1:9/")
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err2:
                crew.main(["check", "--as", "cat"])
        except SystemExit as e:
            assert e.code == 2 and "unreachable" in err2.getvalue().lower()
    finally:
        crew.set_board()
```

Note: `cmd_check` prints its refusal to stderr (existing style), so `run_crew` returns `(code, out, err)` — defined once in Task 5 and reused everywhere.

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 test_crew.py` — Expected: FAIL (no unread condition yet).

- [ ] **Step 3: Implement in `cmd_check` and add the Makefile target**

```make
crew-check:
	@python3 crew.py check || (echo "crew check FAILED — coordinate before you commit" && exit 1)
```

Add `crew-check` to `.PHONY`.

- [ ] **Step 4: Run tests and the target to verify they pass**

Run: `python3 test_crew.py && make test && make crew-check` — Expected: PASS (make crew-check on this dev machine exits 1 with the reason — that is its correct output with no board configured; the target itself is verified by inspection of its exit propagation).

- [ ] **Step 5: Commit**

```bash
git add crew.py Makefile test_crew.py
git commit -m "crew: check gates on unread inbox and stale status; add make crew-check"
```

---

### Task 8: `crew board` liveness block

**Files:**
- Modify: `crew.py` (`cmd_board`)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: existing `rows()`, `age_minutes()`.
- Produces: two new sections in `cmd_board` output — `STALE CLAIMS (sweepable)` (claims with `age >= CLAIM_TTL`, agent + age) and `STATUS` (status rows younger than 6 hours: agent, state, doing, task), placed after `CLAIMS (live)` and before `OPEN TASKS`.

- [ ] **Step 1: Write the failing test**

```python
def test_board_shows_stale_claims_and_status_rows():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        board.put("claims", "gone1", {"agent": "ghost", "heartbeat": old})
        board.put("status", "clint@example.com:cat", {"agent": "cat", "state": "working", "doing": "thing", "task": "ops2"})
        code, out, err = run_crew(["board"], board)
        assert code == 0 and "STALE CLAIMS" in out and "ghost" in out, out
        assert "STATUS" in out and "cat" in out, out
    finally:
        board.stop(); crew.set_board()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 test_crew.py` — Expected: FAIL.

- [ ] **Step 3: Implement in `cmd_board`**

Reuse the extracted `print_messages` helper (Task 6). Status rows older than 6 hours (agents.md fold rule) are skipped; `age_minutes` computes it.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: board shows stale claims and live status rows"
```

---

### Task 9: `crew while` — heartbeat wrapper

**Files:**
- Modify: `crew.py` (`cmd_while`, parser entry, docstring synopsis)
- Test: `test_crew.py`

**Interfaces:**
- Consumes: `cmd_beat`'s claim-refresh logic (extract a `beat_claim(task: str, me: str, doing: str | None) -> None` helper from `cmd_beat` so both paths share it).
- Produces: `cmd_while(args) -> int` — `crew while <task> [--every SECONDS] -- <argv...>`: spawns `subprocess.Popen(args.command)`, then loops `proc.wait(timeout=every)` catching `subprocess.TimeoutExpired` to `beat_claim(task, me, None)` until the child exits; on `KeyboardInterrupt`/`SIGTERM` it terminates the child, releases nothing (the claim outlives the wrapper by design), and re-raises. Returns the child's exit code. `--every` defaults to `BEAT_INTERVAL_S = 300`.

- [ ] **Step 1: Write the failing test**

```python
def test_while_beats_during_a_long_child_and_returns_its_exit_code():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": "2026-11-27T10:00:00Z"})
        code, out, err = run_crew(["while", "ops2", "--every", "1", "--as", "cat", "--", "sleep", "2"], board)
        assert code == 0, (code, out, err)
        age = crew.age_minutes(crew.rows("claims")["ops2"]["heartbeat"])
        assert age < 1, age  # the heartbeat was refreshed while sleep ran
    finally:
        board.stop(); crew.set_board()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `python3 test_crew.py` — Expected: FAIL (argparse refuses `while`).

- [ ] **Step 3: Implement `beat_claim` + `cmd_while` + parser in `crew.py`**

Parser: `while` subcommand with `task` positional, `--every` (type int, default 300), and `command` via `argparse.REMAINDER` after a literal `"--"`. `run_crew` calls `crew.main` in-process, so the test exercises the real subprocess path.

- [ ] **Step 4: Run test to verify it passes**

Run: `python3 test_crew.py` — Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add crew.py test_crew.py
git commit -m "crew: while — keep a claim's heartbeat fresh while a command runs"
```

---

### Task 10: Docs, doctrine section, acp-wake spike procedure

**Files:**
- Modify: `README.md` (command list gains `inbox`, `start`, `while`; exit-code table gains "unread inbox"; the `reads` collection in the row-shape pointer)
- Modify: `agents.md` (new `reads` row shape in the Collections table, matching the row `ack_cursor` writes)
- Create: `docs/acp-wake-spike.md` (procedure + verdict section)
- Modify: `~/.pi/agent/AGENTS.md` (doctrine section, **operator approval required at write time** — this file is outside this repo)
- Test: none (docs); verified by the suite staying green and `make test` passing

**Interfaces:**
- Consumes: everything shipped in Tasks 5–9 for accurate flags in the docs.

- [ ] **Step 1: Update README and agents.md**

README command block gains:

```
    crew inbox [--ack]              what is for you (peek; --ack clears it)
    crew start                      join the board: messages, open tasks, your status row
    crew while <task> -- <cmd...>   keep your claim's heartbeat fresh while a command runs
```

agents.md Collections table gains:

```
| `reads` | `<login>:<agent>` | one row per agent: the inbox cursor |
```

with a row example `{"agent": "cat", "login": "clint@example.com", "cursor": "<ISO stamp>"}` and one sentence: peek never writes; `--ack` and `crew start` move the cursor.

- [ ] **Step 2: Write `docs/acp-wake-spike.md`**

Procedure: (1) create a scratch board artifact (fresh slug, never agent-tubes); (2) start an idle pi session with the board configured; (3) from another session, `crew say` a mention of the idle session's agent; (4) record whether the idle session wakes, the latency, and the failure shape if not. Verdict section at the bottom, filled in during execution (lead session or operator).

- [ ] **Step 3: Draft the doctrine section and apply it with operator approval**

Text to add *below* the `2389-pi-pack:end` marker in `~/.pi/agent/AGENTS.md` (outside the managed fence, so pack setup never overwrites it):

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

**Stop before writing this file and show the exact diff to the operator.** Write only after approval.

- [ ] **Step 4: Final verification and commit**

Run: `make test` — Expected: PASS (all tests). Then commit the repo files:

```bash
git add README.md agents.md docs/acp-wake-spike.md
git commit -m "docs: inbox/start/while, reads row shape, acp-wake spike procedure"
```

- [ ] **Step 5: Run the spike and record the verdict**

The lead session (not a subagent) creates the scratch board, configures an idle session, posts the mention, and records the outcome in `docs/acp-wake-spike.md`; commit the verdict. If a live idle session cannot be driven from here, hand the procedure to the operator and leave the verdict section marked `pending operator run`.

---

## Self-review notes

- Spec coverage: inbox (4, 5), check (7), start (6), --while (9), board liveness (8), spike (10), doctrine (10), reads collection (2, 10). Packaging/CI/release are non-goals — absent deliberately.
- Type consistency: `read_cursor`/`ack_cursor`, `inbox_items`, `beat_claim`, `rows_with_meta`, `row_stamp`, `mentions_me` are named identically across tasks; `run_crew` returns `(code, out, err)` after Task 7's adjustment.
- Pinned calls recorded: claim rows excluded from change detection (Task 4); baseline backlog shown but not gating (Tasks 4–5); status staleness threshold 20 minutes matching the heartbeat rule (Task 7).
