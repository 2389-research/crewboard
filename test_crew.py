#!/usr/bin/env python3
"""Unit tests for crew.py's pure helpers — no board, no network.

    python3 scripts/test_crew.py        # plain asserts, no pytest needed
    python3 -m pytest scripts/test_crew.py

Everything here is a decision that was once wrong and silent: a claim aged by an
hour because of DST, a comment the board could not render, an `--as` the docs use
but the parser rejected, a task id that collides.
"""

from __future__ import annotations

import calendar
import contextlib
import io
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import crew  # noqa: E402  (the script under test sits beside this test)
import fakeboard  # noqa: E402  (in-process board: the row API without a live host)


def run_crew(argv, board):
    """Run crew.main() against the fake board, capturing output and exit code.
    Returns (code, stdout, stderr). Defined once, reused by every later task.

    --board is pinned in argv on purpose: crew.main() calls set_board(--board),
    and set_board(None) re-resolves the environment/default board — the LIVE one.
    Without the pin this helper would read and write production."""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    try:
        crew.set_board(board.url)
        assert crew.BOARD_URL.startswith(board.url), crew.BOARD_URL
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                crew.main(["--board", board.url, *argv])
        except SystemExit as e:
            # A refusal is a string SystemExit ("crew: no task ..."), which `python3
            # crew.py` would print to stderr and exit 1. Handing the string back as
            # `code` would make every refusal test compare a message against 1.
            if isinstance(e.code, str):
                code = 1
                err.write(e.code + "\n")
            else:
                code = e.code or 0
        assert crew.BOARD_URL.startswith(board.url), f"crew.main() left the fake board: {crew.BOARD_URL}"
    finally:
        crew.set_board()  # a raising test must not leave the board on a dead fake port
    return code, out.getvalue(), err.getvalue()


def in_zone(zone: str, call):
    """Run `call` with TZ set to `zone` (tzset is process-global, so restore it)."""
    saved = os.environ.get("TZ")
    os.environ["TZ"] = zone
    time.tzset()
    try:
        return call()
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


def test_parse_iso_is_exact_in_a_dst_zone():
    # America/Denver is UTC-7 in summer (MDT) and UTC-6 in winter (MST). The old
    # `mktime(...) - time.timezone` path read the UTC stamp as local time and
    # subtracted the STANDARD offset, so every claim's age was off by an hour for
    # half the year (and could go negative). Exact epochs pin the whole thing.
    summer = in_zone("America/Denver", lambda: crew.parse_iso("2026-07-15T12:00:00Z"))
    winter = in_zone("America/Denver", lambda: crew.parse_iso("2026-01-15T12:00:00Z"))
    assert summer == 1784116800, summer
    assert winter == 1768478400, winter


def test_parse_iso_does_not_depend_on_the_local_zone():
    stamp = "2026-11-20T21:17:36Z"
    utc = in_zone("UTC", lambda: crew.parse_iso(stamp))
    sydney = in_zone("Australia/Sydney", lambda: crew.parse_iso(stamp))
    denver = in_zone("America/Denver", lambda: crew.parse_iso(stamp))
    expected = calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))
    assert utc == sydney == denver == expected


def test_parse_iso_tolerates_the_hosts_nanoseconds_and_junk():
    assert crew.parse_iso("2026-11-20T21:17:36.605888766Z") == 1795209456
    assert crew.parse_iso("") == 0.0
    assert crew.parse_iso("not a time") == 0.0
    assert crew.parse_iso(None) == 0.0


def test_age_minutes_of_a_recent_heartbeat_is_small_in_a_dst_zone():
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 30 * 60))
    minutes = in_zone("America/Denver", lambda: crew.age_minutes(stamp))
    assert 29 <= minutes <= 31, minutes


def test_age_minutes_of_an_unreadable_stamp_is_huge():
    # A claim nobody can date must read as stale, never as live.
    assert crew.age_minutes("") >= crew.CLAIM_TTL_S
    assert crew.age_minutes("garbage") >= crew.CLAIM_TTL_S


def test_message_key_shape_sorts_by_time():
    key = crew.message_key()
    assert re.fullmatch(r"\d{8}T\d{6}000Z\.[a-z0-9]{4}", key), key
    assert key.endswith("Z." + key.rsplit(".", 1)[1])
    # Compact UTC stamp first: lexicographic order is chronological order.
    earlier = "20261120T211736000Z.aaaa"
    assert earlier < key or earlier[:8] < key[:8]


def test_mint_task_id_is_four_board_characters_and_avoids_taken_ids():
    taken = {"ops2", "drft"}
    ids = {crew.mint_task_id(taken) for _ in range(50)}
    assert len(ids) == 50, "minted ids must not repeat on one board"
    for minted in ids:
        assert re.fullmatch(r"[a-z0-9]{4}", minted), minted
        assert minted not in taken
    # It must actually avoid a board that holds every id but one it can see.
    assert crew.mint_task_id({"aaaa"}) != "aaaa"


def test_say_on_writes_the_fields_the_board_renders():
    # The task drawer renders `text` and tags `agent` (tools/crew-board/app.js). A
    # row written with only author/body is invisible, which is what happened to
    # every task comment until this was fixed — hence the assertion on both.
    captured = {}

    def fake_put(collection, key, value):
        captured.update({"collection": collection, "key": key, "value": value})

    real_put = crew.put
    crew.put = fake_put
    try:
        crew.say_on("ops2", "hello board", "worker-ops2")
    finally:
        crew.put = real_put
    assert captured["collection"] == "task-comments", captured
    assert captured["key"].startswith("ops2."), captured["key"]
    value = captured["value"]
    assert value["text"] == "hello board", value
    assert value["agent"] == "worker-ops2", value
    assert value["task"] == "ops2", value
    assert value["author"] == "worker-ops2" and value["body"] == "hello board", value
    assert value["created_at"].endswith("Z"), value


def test_as_parses_before_and_after_the_subcommand():
    # docs/CREW-PREAMBLE.md and AGENTS.md §6 spell the claim with `--as` LAST. It
    # used to exit 2 there, so the canonical command in the docs did not run.
    parser = crew.build_parser()
    before = parser.parse_args(["--as", "worker-x", "claim", "ops2", "--files", "a,b", "--doing", "x"])
    after = parser.parse_args(["claim", "ops2", "--files", "a,b", "--doing", "x", "--as", "worker-x"])
    equals = parser.parse_args(["claim", "ops2", "--as=worker-x"])
    assert before.as_name == after.as_name == equals.as_name == "worker-x"
    # main() normalizes the SUPPRESS default to None before dispatch.
    assert getattr(parser.parse_args(["claim", "ops2"]), "as_name", None) is None
    # Same for the other canonical verbs, --as last.
    for argv in (["beat", "ops2", "--doing", "x", "--as", "worker-x"],
                 ["done", "ops2", "--note", "x", "--as", "worker-x"],
                 ["block", "ops2", "need a ruling", "--as", "worker-x"],
                 ["say", "-t", "ops2", "review: ok", "--as", "worker-x"]):
        assert parser.parse_args(argv).as_name == "worker-x", argv


def test_task_priority_is_an_int_at_the_parser():
    # The board sorts on priority; a string priority crashes the sort.
    parser = crew.build_parser()
    args = parser.parse_args(["task", "--title", "t", "--priority", "1", "--gh", "30"])
    assert args.priority == 1 and isinstance(args.priority, int), args.priority
    assert args.gh == 30
    try:
        with contextlib.redirect_stderr(io.StringIO()):  # argparse prints usage on refusal
            parser.parse_args(["task", "--title", "t", "--priority", "high"])
    except SystemExit as exit_code:
        assert exit_code.code == 2, exit_code.code
    else:
        raise AssertionError("a non-integer priority must be refused")


def test_board_url_parses_the_host_and_page_shapes():
    # Two shapes, because both are what a person copies: a host, or the board page.
    assert crew.parse_board("https://boards.example") == (
        "https://boards.example", os.environ.get("CREW_SLUG", crew.DEFAULT_SLUG))
    assert crew.parse_board("https://boards.example/p/my-crew/") == ("https://boards.example", "my-crew")
    assert crew.parse_board("https://boards.example/p/my-crew") == ("https://boards.example", "my-crew")


def test_board_url_that_is_neither_host_nor_page_is_refused():
    # Reading the default board after a typo would look like coordination that never
    # happened — so an api path or a bare word is a stop, not a silent fallback.
    for bad in ("https://boards.example/api/v1/artifacts/x", "boards.example", ""):
        try:
            crew.parse_board(bad)
        except SystemExit as refusal:
            assert "--board" in str(refusal.code), refusal.code
        else:
            raise AssertionError(f"parse_board accepted {bad!r}")


def test_board_flag_parses_before_and_after_the_subcommand_and_points_every_url_at_one_board():
    parser = crew.build_parser()
    before = parser.parse_args(["--board", "https://boards.example/p/team-a/", "board"])
    after = parser.parse_args(["board", "--board", "https://boards.example/p/team-a/"])
    assert before.board == after.board == "https://boards.example/p/team-a/"
    assert getattr(parser.parse_args(["board"]), "board", None) is None

    try:
        crew.set_board(after.board)
        assert crew.HOST == "https://boards.example", crew.HOST
        assert crew.SLUG == "team-a", crew.SLUG
        assert crew.DATA == "https://boards.example/api/v1/artifacts/team-a/data", crew.DATA
        assert crew.BOARD_URL == "https://boards.example/p/team-a/", crew.BOARD_URL
        assert "boards-example" in crew.cache_path(), crew.cache_path()
    finally:
        crew.set_board()  # back to the environment's board for every later test


def test_whoami_cache_is_per_board_host():
    # The login is what the WRITING host stamps, so one cache file shared by two
    # boards would answer with the other host's account.
    try:
        crew.set_board("https://one.example/p/a/")
        first = crew.cache_path()
        crew.set_board("https://two.example/p/a/")
        second = crew.cache_path()
    finally:
        crew.set_board()
    assert first != second, (first, second)


def test_run_crew_reports_refusal_exit_1_with_the_message_on_stderr():
    board = fakeboard.FakeBoard()
    board.start()
    try:
        code, out, err = run_crew(["claim", "zzzz", "--files", "a.py", "--doing", "x"], board)
    finally:
        board.stop()
    assert code == 1, code
    assert "no task 'zzzz'" in err, err
    assert "no task" not in out, out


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


def test_read_cursor_tolerates_a_404ing_collection():
    # The fake answers 200-empty for a collection nobody wrote; the live host is allowed
    # to 404 it ("collections appear on first write"), which is a first run, not a dead board.
    real_rows = crew.rows
    try:
        def missing(collection):
            raise SystemExit(f"crew: GET {crew.DATA}/{collection} -> 404: no such collection")
        crew.rows = missing
        cursor, baseline = crew.read_cursor("cat", "clint@example.com")
        assert baseline and abs(crew.parse_iso(cursor) - time.time()) < 60

        def broken(collection):
            raise SystemExit(f"crew: GET {crew.DATA}/{collection} -> 500: boom")
        crew.rows = broken
        try:
            crew.read_cursor("cat", "clint@example.com")
        except SystemExit as e:
            assert "-> 500:" in str(e), e
        else:
            raise AssertionError("a non-404 board failure must not look like a first run")
    finally:
        crew.rows = real_rows


def test_mentions_me_respects_boundaries():
    me, who = "worker-ops2", "clint@example.com"
    assert crew.mentions_me("ping @worker-ops2 please", me, who)
    assert crew.mentions_me("@clint@example.com see the doc", me, who)   # login mention fans out
    assert not crew.mentions_me("ping @worker-ops21 instead", me, who)   # boundary, not substring
    assert crew.mentions_me("ping @worker-ops2.", me, who)               # ordinary prose ends with a period
    assert crew.mentions_me("@clint@example.com.", me, who)              # and so does a login mention
    assert not crew.mentions_me("see @worker-ops2.txt", me, who)         # a dotted suffix is a name, not a sentence end
    assert not crew.mentions_me("@clint@example.comX", me, who)          # case is part of the boundary too
    assert not crew.mentions_me("no mentions here", me, who)
    assert not crew.mentions_me("", me, who)


def test_inbox_selection_finds_mentions_comments_and_task_changes():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"},
                  stamp="2026-11-27T10:00:00Z")
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": "2026-11-27T10:00:00Z"}, stamp="2026-11-27T10:00:00Z")
        board.put("board", "20261127T100100000Z.aaaa",
                  {"agent": "boss", "text": "cat: ping @cat", "created_at": "2026-11-27T10:01:00Z"})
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

def test_inbox_skips_own_rows_even_when_broadcasting():
    # Your own actions are not news to you: a message you posted — or the "claimed by me"
    # comment and task rewrite that `crew claim` writes — must not come back as unread.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        stamp = ago_iso(120)
        board.put("board", board_key(stamp, "mine"),
                  {"agent": "cat", "text": "@cat note to self", "created_at": stamp},
                  updated_by="clint@example.com")
        board.put("board", board_key(stamp, "bbbb"),
                  {"agent": "boss", "text": "general news", "created_at": stamp},
                  updated_by="boss@example.com")
        items = crew.inbox_items("cat", "clint@example.com", ago_iso(3600), baseline=False,
                                 include_broadcast=True)
        assert [i["key"] for i in items] == [board_key(stamp, "bbbb")], items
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


def ago_iso(seconds: int) -> str:
    """An ISO stamp `seconds` in the past, for seeding an inbox with unread rows.

    Relative on purpose: `read_cursor`/`ack_cursor` stamp NOW, so a fixed calendar
    date in a seed silently becomes "already read" the day the clock passes it.
    """
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))


def board_key(stamp: str, suffix: str) -> str:
    """A board message key for a seeded row: the compact stamp first, so it sorts by time."""
    return stamp.replace("-", "").replace(":", "") + "000Z." + suffix


def test_inbox_peek_exits_1_and_does_not_write_the_reads_row():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        read_at = ago_iso(3 * 3600)
        unread_at = ago_iso(2 * 3600)
        board.put("board", board_key(read_at, "aaaa"),
                  {"agent": "boss", "text": "@cat hello", "created_at": read_at})
        board.put("reads", "clint@example.com:cat",
                  {"agent": "cat", "login": "clint@example.com", "cursor": read_at})
        board.put("board", board_key(unread_at, "bbbb"),
                  {"agent": "boss", "text": "@cat again", "created_at": unread_at})
        code, out, err = run_crew(["inbox", "--as", "cat"], board)
        assert code == 1 and "unread" in out and "@cat again" in out, (code, out, err)
        # Peek writes nothing: the cursor is still exactly where it was.
        assert board.rows("reads")["clint@example.com:cat"]["value"]["cursor"] == read_at, board.rows("reads")
    finally:
        board.stop(); crew.set_board()


def test_inbox_ack_clears_and_exits_zero_after():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        stamp = ago_iso(3600)
        board.put("board", board_key(stamp, "bbbb"),
                  {"agent": "boss", "text": "@cat again", "created_at": stamp})
        code, out, err = run_crew(["inbox", "--ack", "--as", "cat"], board)
        assert code == 0 and "@cat again" in out, (code, out, err)
        code2, out2, err2 = run_crew(["inbox", "--as", "cat"], board)
        assert code2 == 0 and "no unread" in out2.lower(), (code2, out2, err2)
    finally:
        board.stop(); crew.set_board()


def test_inbox_board_down_is_exit_2_not_empty():
    # --board is pinned for the same reason run_crew pins it: crew.main() calls
    # set_board(None) when the flag is absent, and that re-resolves $CREW_HOST — the
    # LIVE board — so the test would probe production and pass on a real answer.
    out = io.StringIO(); err = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            crew.main(["--board", "https://127.0.0.1:9/", "inbox", "--as", "cat"])
    except SystemExit as exit_code:
        assert exit_code.code == 2, exit_code.code
        assert "unreachable" in err.getvalue().lower(), err.getvalue()
    else:
        raise AssertionError("a board that is down must not look like an empty inbox")
    finally:
        crew.set_board()
    assert "no unread" not in out.getvalue().lower(), out.getvalue()


def test_inbox_shows_replies_and_broadcasts_only_when_asked():
    # Pins the elif order in inbox_items: mention, then reply, then broadcast.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        read_at = ago_iso(3 * 3600)
        unread_at = ago_iso(2 * 3600)
        question = board_key(read_at, "cat1")
        board.put("board", question,
                  {"agent": "cat", "text": "anyone seen the doc?", "created_at": read_at})
        board.put("board", board_key(unread_at, "bbbb"),
                  {"agent": "boss", "text": "yes, it moved",
                   "reply_to": question, "created_at": unread_at})
        board.put("board", board_key(unread_at, "cccc"),
                  {"agent": "boss", "text": "general news", "created_at": unread_at})
        board.put("reads", "clint@example.com:cat",
                  {"agent": "cat", "login": "clint@example.com", "cursor": read_at})
        code, out, err = run_crew(["inbox", "--as", "cat"], board)
        assert code == 1 and "reply" in out and "yes, it moved" in out, (code, out, err)
        assert "general news" not in out, out          # a plain message needs --broadcast
        code2, out2, err2 = run_crew(["inbox", "--broadcast", "--as", "cat"], board)
        assert code2 == 1 and "broadcast" in out2 and "general news" in out2, (code2, out2, err2)
    finally:
        board.stop(); crew.set_board()


def test_start_shows_the_board_seeds_reads_and_writes_status():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "opn1", {"title": "free work", "owner": "", "status": "backlog", "priority": 1})
        board.put("tasks", "tkn2", {"title": "taken work", "owner": "clint@example.com:other", "status": "doing", "priority": 1})
        code, out, err = run_crew(["start", "--as", "newbie"], board)
        assert code == 0 and "free work" in out and "taken work" not in out, out
        # run_crew restores the environment board in its finally, which on this machine is
        # the LIVE one: re-point at the fake before reading state back through crew.
        crew.set_board(board.url)
        assert crew.BOARD_URL.startswith(board.url), crew.BOARD_URL
        assert crew.rows("status")["clint@example.com:newbie"]["state"] == "working"
        _, baseline = crew.read_cursor("newbie", "clint@example.com")
        assert not baseline, "start must seed the reads row"
    finally:
        board.stop(); crew.set_board()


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
        # A gate reads the inbox, it does not consume it: no reads row appeared, and the
        # next `crew inbox` still shows what check refused on.
        assert board.rows("reads") == {}, board.rows("reads")
    finally:
        board.stop(); crew.set_board()


def test_check_passes_clean_and_reports_board_down_as_2():
    # Two pins the plan's sketch left out, both already established in this file: the
    # refusal goes to stderr (cmd_check's existing style), and --board must be in argv
    # because crew.main() re-resolves the environment board when the flag is absent —
    # without it this test would probe the LIVE board (test_inbox_board_down_is_exit_2
    # documents the same trap).
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 1 and "no live claim" in err, (code, out, err)  # idle agent: 1 with the reason
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err2:
                crew.main(["--board", "https://127.0.0.1:9/", "check", "--as", "cat"])
        except SystemExit as e:
            assert e.code == 2 and "unreachable" in err2.getvalue().lower(), (e.code, err2.getvalue())
        else:
            raise AssertionError("a board that is down must not pass the check")
    finally:
        crew.set_board()


def test_check_fails_on_a_stale_working_status_row():
    # The staleness is the host's `updated_at`, not a field inside the value: `crew
    # beat --doing` rewrites the status row, so a row stamped 25 minutes ago means
    # nobody has heartbeated in 25 minutes. `stamp=` pins that host time.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": crew.now_iso()})
        board.put("status", "clint@example.com:cat",
                  {"agent": "cat", "state": "working", "doing": "editing", "task": "ops2",
                   "note": ""}, stamp=ago_iso(25 * 60))
        # A mid-work agent has a reads row (`crew start` seeds one); without it the owned
        # task row is inside the baseline lookback and the unread condition fires first.
        board.put("reads", "clint@example.com:cat",
                  {"agent": "cat", "login": "clint@example.com", "cursor": crew.now_iso()})
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 1 and "status row" in err and "working" in err, (code, out, err)
        assert "unread" not in err, err  # the earlier conditions must not have fired
    finally:
        board.stop(); crew.set_board()


def test_check_fails_on_a_stale_heartbeat():
    # The check that was already there, pinned: it must still fire before the unread
    # condition, since a claim whose heartbeat aged out is the more urgent drift.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": ago_iso(25 * 60)})
        board.put("board", "20261127T110000000Z.bbbb",
                  {"agent": "boss", "text": "@cat come here", "created_at": crew.now_iso()})
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 1 and "heartbeat is stale" in err, (code, out, err)
        assert "unread" not in err, err
    finally:
        board.stop(); crew.set_board()


def test_check_passes_when_claim_status_and_inbox_are_current():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": crew.now_iso()})
        # Written last, so the cursor is at or past every row above it.
        board.put("reads", "clint@example.com:cat",
                  {"agent": "cat", "login": "clint@example.com", "cursor": crew.now_iso()})
        board.put("status", "clint@example.com:cat",
                  {"agent": "cat", "state": "working", "doing": "editing", "task": "ops2",
                   "note": ""})
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 0 and "holds ops2" in out and err == "", (code, out, err)
    finally:
        board.stop(); crew.set_board()


def test_check_passes_after_a_fresh_claim():
    # The doctrine loop start -> claim -> check must pass its own gate. `crew claim`
    # rewrites the task row and posts a "claimed by me" comment; both are authored by
    # this agent, so they are not unread, and the claim it writes refreshes the status row.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "", "status": "backlog", "priority": 2})
        code, out, err = run_crew(["start", "--as", "cat"], board)
        assert code == 0, (code, out, err)
        # The cursor is whole seconds, so a claim in the same second as `start` would look
        # read even without the fix: cross the boundary to make the echoes genuinely later.
        time.sleep(1.1)
        code, out, err = run_crew(["claim", "ops2", "--files", "crew.py", "--as", "cat"], board)
        assert code == 0 and "claimed ops2" in out, (code, out, err)
        code, out, err = run_crew(["check", "--as", "cat"], board)
        assert code == 0 and "holds ops2" in out, (code, out, err)
    finally:
        board.stop(); crew.set_board()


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


def test_board_with_only_a_status_row_is_not_reported_empty():
    # "board is empty" means nothing is on the board — a liveness section counts. A
    # status row written now is the only thing here, and it is what a human reads to
    # see who is alive, so saying the board is empty over it is a lie.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("status", "clint@example.com:cat",
                  {"agent": "cat", "state": "working", "doing": "thing", "task": "ops2"})
        code, out, err = run_crew(["board"], board)
        assert code == 0 and "STATUS" in out, (code, out, err)
        assert "board is empty" not in out, out
    finally:
        board.stop(); crew.set_board()


def test_while_beats_during_a_long_child_and_returns_its_exit_code():
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "heartbeat": "2026-11-27T10:00:00Z"})
        code, out, err = run_crew(["while", "ops2", "--every", "1", "--as", "cat", "--", "sleep", "2"], board)
        assert code == 0, (code, out, err)
        # run_crew restores the environment board in its finally, which on this machine is
        # the LIVE one: read the fake's store directly instead of through crew.
        age = crew.age_minutes(board.rows("claims")["ops2"]["value"]["heartbeat"])
        assert age < 1, age  # the heartbeat was refreshed while sleep ran
    finally:
        board.stop(); crew.set_board()


def test_while_keeps_the_status_row_fresh():
    # A wrapped run long enough to matter also has to keep the status row provably alive:
    # `crew check` fails an agent whose row says working but was last written 20+ minutes
    # ago, so a correct 40-minute run must not trip it. The beats write the claim's `doing`
    # back into the status row, which is what re-stamps it.
    board = fakeboard.FakeBoard(); board.start()
    try:
        crew.set_board(board.url)
        board.put("tasks", "ops2", {"title": "t", "owner": "clint@example.com:cat", "status": "doing"})
        board.put("claims", "ops2", {"agent": "cat", "doing": "running the long build",
                                     "heartbeat": ago_iso(60)})
        board.put("status", "clint@example.com:cat",
                  {"agent": "cat", "state": "working", "doing": "old work", "task": "ops2",
                   "note": ""}, stamp=ago_iso(25 * 60))
        code, out, err = run_crew(["while", "ops2", "--every", "1", "--as", "cat", "--", "sleep", "2"], board)
        assert code == 0, (code, out, err)
        status = board.rows("status")["clint@example.com:cat"]
        assert crew.age_minutes(status["updated_at"]) < 2, status  # re-stamped during the run
        assert status["value"]["doing"] == "running the long build", status
    finally:
        board.stop(); crew.set_board()


def main() -> int:
    tests = [(name, value) for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failures = 0
    for name, test in tests:
        try:
            test()
        except Exception as error:  # noqa: BLE001 — a test runner reports, it does not classify
            failures += 1
            print(f"FAIL {name}: {type(error).__name__}: {error}")
        else:
            print(f"ok   {name}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
