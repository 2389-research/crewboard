#!/usr/bin/env python3
"""crew — declare, coordinate, and report work on a crew board.

Every agent working a shared repo (session or subagent) runs `crew` instead of
hand-rolled curl. The board is the coordination record: a claim is a lock, a
heartbeat is proof of life, and a status row is what a human reads to see who is
doing what.

    crew board                      what is taken, what is open, what was said
    crew start                      join the board: read it, write your status, seed your inbox
    crew inbox [--ack]              what is unread for me; --ack marks it read
    crew task [<id>] --title "..."  create the task row a claim requires
    crew claim <task> --files a,b   declare intent before you touch files
    crew beat <task> --doing "..."  heartbeat + progress (every milestone)
    crew while <task> -- <cmd>      keep the heartbeat fresh while a command runs
    crew say [-t <task>] "text"     post to the board, optionally on a task
    crew done <task> --note "..."   release the claim, mark the task for review
    crew block <task> "what I need" mark blocked and say what you need
    crew whoami                     your login and agent name
    crew check                      non-zero if you are working with no live claim

Identity: `--as NAME` (before or after the subcommand), else $CREW_AGENT, else the
pi session id's last 6. The login comes from the artifact host (Tailscale) — you
cannot write as anyone else.

Exit codes: 0 success, 1 a command refused (no live claim, live claim held by
someone else, unread inbox items), 2 the board could not be reached — "board down"
is never reported as "board empty" or "you have no claim".

Board: any artifact-host deployment of the same row API. Point at one with
`--board https://host/p/<slug>/` (or just `--board https://host`, with the slug
from $CREW_SLUG), or the same two values in the environment. The default is the
agent-tubes board, so an unconfigured install works there out of the box.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import random
import re
import string
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "0.1.0"

DEFAULT_HOST = "https://artifacts.folk-fujita.ts.net"
DEFAULT_SLUG = "agent-tubes-crew"
# The directory artifact `crew broadcast --all` cross-posts to; org-specific, so it
# is a default to override rather than a fact about the tool.
DEFAULT_DIRECTORY = "2389-crew-directory"

# Set by set_board() at import (environment) and again by main() when --board is
# given, so every URL in the module names the same board.
HOST = DEFAULT_HOST
SLUG = DEFAULT_SLUG
DATA = ""
BOARD_URL = ""

# A claim is live while its heartbeat is younger than this. After it, the claim is
# stale: another agent may take the work, and `crew sweep` clears it.
CLAIM_TTL_S = 45 * 60
# How often `crew while` refreshes a claim's heartbeat under a long command: well inside
# CLAIM_TTL_S, so a claim never goes stale while the command it wraps is still running.
BEAT_INTERVAL_S = 300
# How far back a first run of `crew inbox` looks, having no cursor yet. A bound, not a
# fact about the board: a new reader gets one day of backlog instead of all of history.
LOOKBACK_S = 24 * 3600
# `crew check` refuses past this age on a heartbeat or a `working` status row: well
# inside CLAIM_TTL_S, so the lock is still provably held when the gate complains.
CHECK_AGE_MIN = 20
# A status row older than this folds away on the board (agents.md's rule): past it the
# agent is not visibly alive, so `crew board` stops showing the row.
STATUS_FOLD_MIN = 6 * 60
# 4 lowercase letters/digits: the id shape the board mints and agents.md documents.
ID_ALPHABET = string.ascii_lowercase + string.digits


def parse_board(value: str, source: str = "--board") -> tuple[str, str]:
    """(host, slug) from a board URL — the two shapes a person copies from a browser.

    ``https://host`` is a host: the slug comes from $CREW_SLUG, else the default.
    ``https://host/p/<slug>/`` is the board page itself: the slug is parsed out of it.
    A path that is neither (``/api/v1/...``) is a mistake worth stopping on, because
    silently reading the default board would look like coordination that never happened.
    """
    text = (value or "").strip()
    if "://" not in text:
        raise SystemExit(f"crew: {source} wants a URL: https://host or https://host/p/<slug>/ (got {value!r})")
    parts = urllib.parse.urlsplit(text)
    host = f"{parts.scheme}://{parts.netloc}"
    segments = [segment for segment in parts.path.split("/") if segment]
    if len(segments) >= 2 and segments[0] == "p":
        return host, segments[1]
    if segments:
        raise SystemExit(f"crew: {source} wants https://host or https://host/p/<slug>/ (got {value!r})")
    return host, os.environ.get("CREW_SLUG", DEFAULT_SLUG)


def env_board() -> tuple[str, str]:
    """The board the environment names, else the agent-tubes default.

    $CREW_HOST is the one spelling going forward; $ARTIFACT_HOST_URL is what the
    scripts already deployed in other repos export, so it still works.
    """
    configured = os.environ.get("CREW_HOST") or os.environ.get("ARTIFACT_HOST_URL")
    if configured:
        return parse_board(configured, "CREW_HOST")
    return DEFAULT_HOST, os.environ.get("CREW_SLUG", DEFAULT_SLUG)


def set_board(value: str | None = None) -> None:
    """Point every module-level URL at one board: --board if given, else the environment."""
    global HOST, SLUG, DATA, BOARD_URL
    HOST, SLUG = parse_board(value) if value else env_board()
    DATA = f"{HOST}/api/v1/artifacts/{SLUG}/data"
    BOARD_URL = f"{HOST}/p/{SLUG}/"


def cache_path() -> str:
    """The whoami cache file for the current board; the login is per writing host."""
    host_tag = "".join(char if char.isalnum() else "-" for char in HOST.split("://", 1)[-1])
    return os.path.join(os.environ.get("TMPDIR", "/tmp"), f"crew-whoami-{host_tag}.json")


set_board()


class BoardUnreachable(RuntimeError):
    """The board could not be read or written (host down, no tailnet, timeout).

    Distinct from an HTTP error the board answered: that means the row or the
    request was wrong, this means nobody answered at all. Callers must not turn
    this into "board is empty" — cmd_board/cmd_check report it as exit 2.
    """


def agent_name(explicit: str | None) -> str:
    if explicit:
        return explicit
    for key in ("CREW_AGENT", "CREW_AGENT_NAME", "PI_SUBAGENT_AGENT", "PI_AGENT"):
        if os.environ.get(key):
            return os.environ[key]
    session = os.environ.get("PI_INTERCOM_SESSION_ID") or os.environ.get("PI_SESSION_ID") or ""
    return f"session-{session[:6]}" if session else "session"


def mentions_me(text: str, me: str, who: str) -> bool:
    """True when the text names @<me> or @<who> at a word boundary.

    A login mention fans out to every agent on that login (matching is per-text,
    not per-agent), so both targets are searched. The trailing lookahead is the
    boundary: `\\b` fails after the `.com` of an email login, and would let
    `@worker-ops21` match `@worker-ops2`. A name character (`[A-Za-z0-9_@-]`) after the
    target keeps the name going, so `@clint@example.comX` is a different name. A `.` is
    allowed only as sentence punctuation — `ping @worker-ops2.` — and not when a word
    follows it, which is why `@worker-ops2.txt` is no mention. An empty target is
    skipped — it would otherwise match any bare `@`.
    """
    for target in (me, who):
        if target and re.search(rf"@{re.escape(target)}(?![A-Za-z0-9_@-]|\.\w)", text):
            return True
    return False


def login() -> str:
    """The Tailscale login the host attributes writes to. Cached per boot and per host."""
    cache = cache_path()
    if os.path.exists(cache):
        try:
            with open(cache) as handle:
                cached = json.load(handle)
            if cached.get("account"):
                return cached["account"]
        except (OSError, ValueError):
            pass
    answer = call("GET", f"{HOST}/api/v1/whoami")
    with open(cache, "w") as handle:
        json.dump(answer, handle)
    return answer["account"]


def call(method: str, url: str, body=None):
    headers = {"User-Agent": f"crewboard/{__version__}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(detail)
            message = parsed.get("error", detail)
            hint = parsed.get("hint")
            raise SystemExit(f"crew: {method} {url} -> {error.code}: {message}"
                             + (f"\n       hint: {hint}" if hint else "")) from None
        except ValueError:
            raise SystemExit(f"crew: {method} {url} -> {error.code}: {detail[:300]}") from None
    except urllib.error.URLError as error:
        # Avoid the board is fine; losing coordination is not — say so in your report.
        raise BoardUnreachable(str(error.reason)) from None
    except (TimeoutError, OSError) as error:
        raise BoardUnreachable(str(error)) from None


def rows(collection: str) -> dict[str, dict]:
    """Every row of a collection, keyed by row key. Raises BoardUnreachable."""
    answer = call("GET", f"{DATA}/{collection}")
    items = answer.get("items") or []
    return {item["key"]: (item.get("value") or {}) for item in items}


def rows_with_meta(collection: str) -> dict[str, dict]:
    """Every row of a collection with the host's envelope, keyed by row key.

    Key -> ``{"value": dict, "updated_at": str, "updated_by": str}``. `rows()` drops
    those stamps, which is right for claim and task state (the value carries its own
    heartbeat) but wrong for the inbox: unread means "row time > my read cursor", and
    for a row that never dated itself the host's `updated_at` is the only time there is.
    Raises BoardUnreachable.
    """
    answer = call("GET", f"{DATA}/{collection}")
    items = answer.get("items") or []
    return {item["key"]: {"value": item.get("value") or {},
                          "updated_at": item.get("updated_at", ""),
                          "updated_by": item.get("updated_by", "")}
            for item in items}


def row_stamp(value: dict, meta: dict) -> str:
    """When the row happened, as an ISO stamp for comparing to a cursor; "" if undateable.

    `created_at` first: it is the author's intent and survives a later edit (a message
    keeps the time it was said, not the time it last changed). The host's `updated_at`
    is the fallback for rows that never carried one — a task row rewritten by a status
    change. Junk falls through to "", which callers must treat as old, never as new:
    an unreadable stamp must not make a row permanently unreadable-but-unread.
    """
    for candidate in (value.get("created_at"), meta.get("updated_at")):
        if parse_iso(candidate or ""):
            return candidate
    return ""


def read_cursor(me: str, who: str) -> tuple[str, bool]:
    """This agent's inbox cursor and whether it is a baseline: ``(cursor_iso, baseline)``.

    The cursor is a board row in the additive `reads` collection, keyed `login:agent`,
    so it follows a person across machines instead of living in one checkout.

    No row, or a row whose cursor does not parse, is a first run: the cursor is now and
    baseline is True, which tells the caller to show a bounded lookback (LOOKBACK_S)
    rather than every row ever written. Read-only on purpose — only `ack_cursor`
    writes, so `crew inbox` can peek without marking anything read.
    """
    try:
        row = rows("reads").get(f"{who}:{me}") or {}
    except SystemExit as e:
        # The live host may 404 a collection nobody has written yet ("collections appear
        # on first write"): that is a first run, not a dead board. Anything else raises.
        if "-> 404:" not in str(e):
            raise
        row = {}
    cursor = row.get("cursor") or ""
    return (cursor, False) if parse_iso(cursor) else (now_iso(), True)


def ack_cursor(me: str, who: str) -> None:
    """Mark `me`'s inbox read up to now, by rewriting that agent's `reads` row.

    The row is read first and updated rather than replaced, because the host replaces a
    row wholesale: anything else a reader keeps there would be lost by a bare PUT.
    """
    key = f"{who}:{me}"
    row = dict(rows("reads").get(key) or {})
    row.update({"agent": me, "login": who, "cursor": now_iso()})
    put("reads", key, row)


def put(collection: str, key: str, value: dict):
    call("PUT", f"{DATA}/{collection}/{urllib.parse.quote(key, safe=':@')}", value)


def delete(collection: str, key: str):
    """Raises BoardUnreachable — a delete that did not happen is not a no-op.
    EXCEPTION: a missing row (404) IS the goal state, so it is a no-op here."""
    try:
        call("DELETE", f"{DATA}/{collection}/{urllib.parse.quote(key, safe=':@')}")
    except SystemExit as e:
        # A missing row (404) is the goal state of a delete — a no-op, not a failure.
        if "-> 404:" not in str(e):
            raise


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def parse_iso(text: str) -> float:
    """Seconds since epoch for a host-stamped ISO time; 0 when unreadable.

    The stamps are UTC (``...Z``), so this must not go through mktime: mktime reads
    a struct_time as local time, and ``time.timezone`` is the *standard* offset, so
    a DST-observing host aged every claim by an hour for half the year. timegm
    takes the struct_time as UTC and needs no offset at all.
    """
    try:
        return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, TypeError):
        return 0.0


def age_minutes(stamp: str) -> float:
    seconds = parse_iso(stamp)
    return (time.time() - seconds) / 60 if seconds else 10**6


def message_key() -> str:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    return f"{stamp}000Z.{''.join(random.choices(ID_ALPHABET, k=4))}"


def mint_task_id(taken) -> str:
    """A 4-character task id nobody on the board holds (agents.md's id shape)."""
    for _ in range(200):
        candidate = "".join(random.choices(ID_ALPHABET, k=4))
        if candidate not in taken:
            return candidate
    raise SystemExit("crew: could not mint an unused task id; pass one explicitly")


# ---------------------------------------------------------------- commands

def cmd_whoami(args):
    print(json.dumps({"login": login(), "agent": agent_name(args.as_name),
                      "board": BOARD_URL}, indent=1))


def print_messages(board_rows: dict[str, dict], count: int = 8) -> None:
    """The last `count` board messages, oldest first, one line each.

    Shared by `crew board` and `crew start`, so a returning agent and a joining one
    read the conversation in the same shape. Prints nothing at all when the board has
    no messages — a header over an empty list reads as "messages lost".
    """
    recent = sorted(board_rows.items(), key=lambda kv: kv[0], reverse=True)[:count]
    if not recent:
        return
    print("LATEST MESSAGES")
    for key, message in reversed(recent):
        # `text` is what the board renders; `body` is the older shape some rows still carry.
        text = str(message.get("text") or message.get("body") or "").replace("\n", " ")
        who = message.get("agent") or message.get("author") or "?"
        print(f"  {message.get('created_at', key)[:16]} {who:18s} {text[:70]}")
    print()


def cmd_board(args):
    """The read-before-you-start view: claims, stale claims, status, open tasks, latest messages."""
    claims = rows("claims")
    tasks = rows("tasks")
    board_rows = rows("board")
    # A status row's age is the host's `updated_at`, not a field in the value: `crew beat`
    # rewrites the whole row, so a row nobody has written for hours is an agent nobody
    # has heard from. Same stamp `crew check` reads.
    status_rows = rows_with_meta("status")
    live = {k: v for k, v in claims.items() if age_minutes(v.get("heartbeat", "")) < CLAIM_TTL_S / 60}
    stale = {k: v for k, v in claims.items() if age_minutes(v.get("heartbeat", "")) >= CLAIM_TTL_S / 60}
    recent_status = {k: row for k, row in status_rows.items()
                     if age_minutes(row.get("updated_at", "")) < STATUS_FOLD_MIN}

    if live:
        print("CLAIMS (live)")
        for task, claim in sorted(live.items()):
            files = ", ".join(claim.get("files") or []) or "no files named"
            print(f"  {task:6s} {claim.get('agent', '?'):22s} {claim.get('doing', '')[:44]:46s} "
                  f"{int(age_minutes(claim.get('heartbeat', '')))}m  [{files}]")
        print()

    # Stale claims are the agents a human most needs to see: they are still on the board
    # but no longer holding anything, and `crew sweep` is what clears them.
    if stale:
        print("STALE CLAIMS (sweepable)")
        for task, claim in sorted(stale.items()):
            print(f"  {task:6s} {claim.get('agent', '?'):22s} "
                  f"{int(age_minutes(claim.get('heartbeat', '')))}m")
        print()

    if recent_status:
        print("STATUS")
        for key, row in sorted(recent_status.items(),
                               key=lambda kv: (str(kv[1]["value"].get("agent") or ""), kv[0])):
            status = row["value"]
            print(f"  {(status.get('agent') or '?')!s:22s} {(status.get('state') or '?')!s:8s} "
                  f"{str(status.get('doing') or '')[:44]:46s} {status.get('task') or '-'}")
        print()

    open_tasks = [(k, v) for k, v in tasks.items() if v.get("status") != "done"]
    # A priority written as a string ("p1") must not kill the sort: coerce it to the
    # back of the list rather than TypeError-ing the whole board (it happened).
    def priority_of(entry):
        p = entry[1].get("priority", 9)
        return p if isinstance(p, int) else 9
    open_tasks.sort(key=lambda kv: (priority_of(kv), kv[0]))
    if open_tasks:
        print("OPEN TASKS")
        for key, task in open_tasks:
            owner = task.get("owner") or "-"
            print(f"  {key:6s} p{task.get('priority', '?')} {task.get('status', '?'):8s} {owner:22s} "
                  f"{str(task.get('title', ''))[:56]}")
        print()

    print_messages(board_rows)

    if not (live or stale or recent_status or open_tasks or board_rows):
        print("board is empty — nothing claimed, nothing open, nothing said")
    print(f"board: {BOARD_URL}")


def cmd_inbox(args) -> int:
    """What is unread for you, one line each. Prints only — a peek must not erase state.

    Exit 1 when unread items came back, so a harness gate can fail on them; 0 when the
    inbox is empty. A first run (no `reads` row) is a baseline: it shows a bounded
    lookback and exits 0 regardless, because every existing agent's tooling would
    otherwise fail on day one for an inbox nobody opted into. `--ack` prints first and
    moves the cursor after, so the items are on screen before the state changes.
    """
    me = agent_name(args.as_name)
    who = login()
    cursor, baseline = read_cursor(me, who)
    items = inbox_items(me, who, cursor, baseline, include_broadcast=args.broadcast)
    for item in items:
        text = " ".join(item["text"].split())  # one item, one line: rows may carry newlines
        print(f"  {item['stamp'][:16]} {item['kind']:12s} {item['task'] or item['collection']:6s} "
              f"{item['agent']:18s} {text[:64]}")
    print(f"{len(items)} unread {'item' if len(items) == 1 else 'items'} for {me}"
          if items else f"no unread items for {me}")
    if baseline:
        print("first run: inbox baseline set to now; older mentions are not tracked")
    if args.ack:
        ack_cursor(me, who)
        print(f"marked read up to now for {me}")
        return 0
    if items:
        print("not marked read — run `crew inbox --ack` when you have taken them in")
    return 1 if items and not baseline else 0


def cmd_start(args) -> int:
    """Onboarding: read what the board says, then join it.

    Prints the recent conversation and the work nobody holds, then writes this agent's
    status row and seeds its `reads` row, so a joining agent is visible on the board and
    its inbox starts at now instead of at the whole history. Always 0: joining is not a
    gate — `crew inbox` is the gate, and it owns the exit-1-on-unread rule.
    """
    me = agent_name(args.as_name)
    who = login()
    tasks = rows("tasks")
    claims = rows("claims")
    print_messages(rows("board"))

    held = {k for k, v in claims.items() if age_minutes(v.get("heartbeat", "")) < CLAIM_TTL_S / 60}
    free = [(k, v) for k, v in tasks.items()
            if v.get("status") != "done" and not v.get("owner") and k not in held]
    # Same coercion as `crew board`: a priority written as a string ("p1") goes to the
    # back of the list instead of TypeError-ing the onboarding read.
    free.sort(key=lambda kv: (kv[1].get("priority") if isinstance(kv[1].get("priority"), int) else 9,
                              kv[0]))
    if free:
        print("OPEN, UNOWNED TASKS")
        for key, task in free:
            print(f"  {key:6s} p{task.get('priority', '?')} {task.get('status', '?'):8s} "
                  f"{str(task.get('title', ''))[:56]}")
        print()
    else:
        print("nothing open and unowned — ask on the board what to pick up")

    put("status", f"{who}:{me}", {
        "agent": me, "state": "working", "doing": "joined; reading the board",
        "task": "", "note": "onboarded by crew start",
    })
    ack_cursor(me, who)
    print(f"joined as {me} ({who}); board: {BOARD_URL}")
    return 0


def cmd_task(args):
    """Create a task row — the route `crew claim` needs, so nobody hand-curls the board."""
    tasks = rows("tasks")
    who = login()
    task_id = args.task
    if task_id:
        if task_id in tasks and not args.force:
            raise SystemExit(f"crew: task {task_id} already exists ({tasks[task_id].get('title', '?')}).\n"
                             f"       Comment on it with `crew say -t {task_id} \"...\"` instead.")
        if task_id in tasks:
            print(f"crew: {task_id} exists; rewriting its row (--force)", file=sys.stderr)
    else:
        task_id = mint_task_id(tasks)
    row = {
        "title": args.title,
        "body": args.body,
        "status": "backlog",
        # An int, always: the board sorts by priority and a string crashes the sort.
        "priority": int(args.priority),
        "owner": "",
        "labels": [part.strip() for part in (args.labels or "").split(",") if part.strip()],
        "parent": args.parent,
        "blocks": [],
        "created_by": who,
        "created_at": now_iso(),
    }
    if args.gh:
        row["gh"] = int(args.gh)
    put("tasks", task_id, row)
    print(f"created task {task_id} (p{row['priority']}, {row['status']}) — {row['title']}\n"
          f"  claim it: crew claim {task_id} --files <paths> --doing \"...\"")


def cmd_claim(args):
    tasks = rows("tasks")
    claims = rows("claims")
    me = agent_name(args.as_name)
    who = login()
    task = tasks.get(args.task)
    if task is None:
        raise SystemExit(f"crew: no task {args.task!r} on the board.\n"
                         f"       Create it with `crew task {args.task} --title \"...\"`, "
                         f"or pick one from `crew board`.")

    existing = claims.get(args.task)
    if existing is not None and not args.force:
        holder = existing.get("agent", "?")
        minutes = int(age_minutes(existing.get("heartbeat", "")))
        if holder != me and minutes < CLAIM_TTL_S / 60:
            raise SystemExit(
                f"crew: {args.task} is claimed by {holder} ({minutes}m ago, live).\n"
                f"       Stopping is correct here: that is the one-writer rule.\n"
                f"       Coordinate with `crew say -t {args.task} \"...\"`, or take it with --force\n"
                f"       if you have agreed with the holder that the claim is dead.")

    files = [part.strip() for part in (args.files or "").split(",") if part.strip()]
    put("claims", args.task, {
        "task": args.task,
        "agent": me,
        "login": who,
        "session": os.environ.get("PI_INTERCOM_SESSION_ID") or os.environ.get("PI_SESSION_ID", ""),
        "files": files,
        "doing": args.doing or str(task.get("title", "")),
        "since": now_iso(),
        "heartbeat": now_iso(),
    })

    task = dict(task)
    task["owner"] = f"{who}:{me}"
    task["status"] = args.status
    put("tasks", args.task, task)
    put("status", f"{who}:{me}", {
        "agent": me, "state": "working",
        "doing": args.doing or str(task.get("title", "")),
        "task": args.task, "note": f"claimed; files: {', '.join(files) or 'none named'}",
    })
    say_on(args.task, f"claimed by {me}" + (f" — files: {', '.join(files)}" if files else ""), me)
    print(f"claimed {args.task} as {me} ({who}); board: {BOARD_URL}")


def say_on(task: str | None, text: str, me: str):
    """Thread a message on a task (task-comments) or post to the board.

    The task drawer renders `text` and names `agent` (tools/crew-board/app.js), so
    those are the fields that make a comment visible. `author`/`body` are written
    alongside: rows written before this were in that shape, and one shape is worth
    more than whichever writer wins.
    """
    stamp = now_iso()
    if task:
        put("task-comments", f"{task}.{message_key()}", {
            "task": task, "agent": me, "text": text,
            "author": me, "body": text, "created_at": stamp,
        })
    else:
        put("board", message_key(), {"agent": me, "text": text, "created_at": stamp})


def inbox_items(me: str, who: str, cursor: str, baseline: bool,
                include_broadcast: bool = False) -> list[dict]:
    """The rows that are for `me`, oldest first: what `crew inbox` shows.

    One item is ``{"kind", "collection", "key", "stamp", "task", "text", "agent"}``.
    `kind` says why it is here — a `mention` of @me or @who, a `reply` to a message I
    wrote, a `comment` on a task I claim or own, a `task-change` on such a task, or a
    plain `broadcast` (only when asked for) — and `task` is the task id, "" for board
    rows. `agent` is who wrote the row: the author field the board renders, or the
    host's `updated_by` for a task change, which has no author of its own.

    Unread means `stamp > cursor`. A baseline run has no cursor yet, so it shows the
    last LOOKBACK_S instead of all of history. Stamps are compared through `parse_iso`,
    never as strings: they arrive in mixed shapes (nanoseconds or not) and string order
    is not time order. A stamp that does not parse is 0 — old, never new.

    Claims are read only to learn which tasks are mine: every heartbeat rewrites that
    row, so diffing claims would report one claim as unread forever. The task rows are
    diffed instead, by the host's `updated_at` — see the note on the task loop below.
    """
    threshold = time.time() - LOOKBACK_S if baseline else parse_iso(cursor)
    board_rows = rows_with_meta("board")
    comments = rows_with_meta("task-comments")
    tasks = rows_with_meta("tasks")

    mine_tasks = {task_id for task_id, claim in rows("claims").items()
                  if claim.get("agent") == me
                  and age_minutes(claim.get("heartbeat", "")) < CLAIM_TTL_S / 60}
    for task_id, meta in tasks.items():
        owner = str(meta["value"].get("owner") or "")
        if owner and owner in (who, f"{who}:{me}"):
            mine_tasks.add(task_id)

    def replies_to_me(value: dict) -> bool:
        """A board row replying to a message I wrote, by its `reply_to` key."""
        target = (board_rows.get(str(value.get("reply_to") or "")) or {}).get("value") or {}
        author = str(target.get("agent") or target.get("author") or "")
        return bool(author) and author == me

    items: list[dict] = []
    for key, meta in board_rows.items():
        value = meta["value"]
        stamp = row_stamp(value, meta)
        if parse_iso(stamp) <= threshold:
            continue
        if str(value.get("agent") or value.get("author") or "") == me:
            continue  # your own actions are not news to you (a broadcast echo included)
        # `text` is what the board renders; `body` is the older shape some rows carry.
        text = str(value.get("text") or value.get("body") or "")
        if mentions_me(text, me, who):
            kind = "mention"
        elif replies_to_me(value):
            kind = "reply"
        elif include_broadcast:
            kind = "broadcast"
        else:
            continue
        items.append({"kind": kind, "collection": "board", "key": key,
                      "stamp": stamp, "task": "", "text": text,
                      "agent": str(value.get("agent") or value.get("author") or "")})

    for key, meta in comments.items():
        value = meta["value"]
        stamp = row_stamp(value, meta)
        if parse_iso(stamp) <= threshold:
            continue
        if str(value.get("agent") or value.get("author") or "") == me:
            continue  # your own actions are not news to you ("claimed by me" and the like)
        text = str(value.get("text") or value.get("body") or "")
        # The key is `<taskid>.<stamp>.<rand>`, so its first segment is the task id
        # even for a row that never wrote the field.
        task_id = str(value.get("task") or key.split(".", 1)[0])
        if mentions_me(text, me, who):
            kind = "mention"
        elif task_id in mine_tasks:
            kind = "comment"
        else:
            continue
        items.append({"kind": kind, "collection": "task-comments", "key": key,
                      "stamp": stamp, "task": task_id, "text": text,
                      "agent": str(value.get("agent") or value.get("author") or "")})

    for key, meta in tasks.items():
        # A task row keeps its `created_at` for life, so the host's `updated_at` is the
        # change time: `row_stamp`'s created_at-first preference is for messages (Task
        # 2's brief), and would otherwise hide every change to a task older than the
        # cursor — a task moved to review would never reach the inbox.
        stamp = meta["updated_at"]
        if key not in mine_tasks or parse_iso(stamp) <= threshold:
            continue
        if meta.get("updated_by") == who:
            continue  # your own actions are not news to you (claim/done rewrite the task)
        items.append({"kind": "task-change", "collection": "tasks", "key": key,
                      "stamp": stamp, "task": key,
                      "text": str(meta["value"].get("title") or ""),
                      "agent": str(meta.get("updated_by") or "")})

    items.sort(key=lambda item: parse_iso(item["stamp"]))  # stable: ties keep board order
    return items


def cmd_say(args):
    me = agent_name(args.as_name)
    say_on(args.task, args.text, me)
    print(f"said{' on ' + args.task if args.task else ''} as {me}")


def beat_claim(task: str, me: str, doing: str | None = None, *, force: bool = False,
               state: str = "working", note: str = "") -> str:
    """Refresh `task`'s heartbeat as `me`; with `doing`, rewrite this agent's status row too.

    Shared by `crew beat` and `crew while`, so a claim is kept alive one way. Returns the
    stamp written, which is what `crew beat` prints. `force` takes a claim another agent
    holds (`crew beat --force`). Raises SystemExit with `crew beat`'s refusal when there
    is no claim row or the claim is not ours, and BoardUnreachable when the board does not
    answer: a heartbeat that did not land is not proof of life.
    """
    claim = rows("claims").get(task)
    if claim is None:
        raise SystemExit(f"crew: {task} has no claim row — run `crew claim {task} --files ...` first.")
    if claim.get("agent") != me and not force:
        raise SystemExit(f"crew: {task} is claimed by {claim.get('agent')}, not {me}.")
    claim = dict(claim)
    claim["heartbeat"] = now_iso()
    if doing:
        claim["doing"] = doing
    put("claims", task, claim)
    if doing:
        put("status", f"{login()}:{me}", {
            "agent": me, "state": state, "doing": doing, "task": task, "note": note,
        })
    return claim["heartbeat"]


def cmd_beat(args):
    me = agent_name(args.as_name)
    heartbeat = beat_claim(args.task, me, args.doing or None, force=args.force,
                           state=args.state, note=args.note)
    print(f"{args.task}: heartbeat {heartbeat}")


def cmd_while(args) -> int:
    """Keep a claim alive for the length of a command: `crew while ops2 -- make test`.

    Runs `args.command` as a child process and beats the claim's heartbeat every `--every`
    seconds (BEAT_INTERVAL_S by default, well inside CLAIM_TTL_S) until the child exits,
    then returns the child's exit code — a long build needs no `crew beat` calls in the
    middle of it. Being inside the wrapper is the proof of life; nothing is released on
    the way out, because the claim outlives the wrapper by design. While keeps both the
    claim and this agent's status row provably alive, so a long run does not trip
    `crew check`'s stale-status gate. Ctrl-C terminates the child and then re-raises, so
    the interrupt still stops the run.

    If the claim cannot be refreshed mid-loop — the board stopped answering, or the claim
    row is gone — the child is terminated and the error propagates: work must not outlive
    proof that it is claimed.
    """
    me = agent_name(args.as_name)
    # The claim's own `doing` is what every beat writes into the status row, so one read
    # here is enough to keep that row fresh for the whole run.
    claim = rows("claims").get(args.task) or {}
    claim_doing = str(claim.get("doing") or "") or None
    proc = subprocess.Popen(args.command)
    try:
        while True:
            try:
                return proc.wait(timeout=args.every)
            except subprocess.TimeoutExpired:
                beat_claim(args.task, me, claim_doing)
    except (KeyboardInterrupt, SystemExit, BoardUnreachable):
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()  # a child that ignores SIGTERM must not hang the shell
            proc.wait()
        raise


def cmd_block(args):
    me = agent_name(args.as_name)
    who = login()
    put("status", f"{who}:{me}", {
        "agent": me, "state": "blocked", "doing": args.text, "task": args.task,
        "note": "blocked — see task comments",
    })
    say_on(args.task, f"BLOCKED ({me}): {args.text}", me)
    print(f"{args.task}: marked blocked; a human sees this on the board")


def cmd_done(args):
    me = agent_name(args.as_name)
    who = login()
    tasks = rows("tasks")
    task = tasks.get(args.task)
    if task is None:
        if not args.create:
            raise SystemExit(
                f"crew: no task {args.task!r} on the board — likely a typo, and a typo must not\n"
                f"       invent a row. Create it with `crew task {args.task} --title \"...\"`, or\n"
                f"       pass --create to write the row as you close it.")
        task = {"title": args.title or args.task, "body": "", "owner": "",
                "priority": 2, "created_at": now_iso(), "created_by": who}
    task = dict(task)
    task["status"] = args.status
    if args.status == "done":
        task["closed_at"] = now_iso()
        task["closed_reason"] = "done"
    put("tasks", args.task, task)
    delete("claims", args.task)
    put("status", f"{who}:{me}", {
        "agent": me, "state": "idle", "doing": f"finished {args.task}", "task": "",
        "note": args.note or "",
    })
    say_on(args.task, f"{args.task} -> {args.status} ({me})" + (f": {args.note}" if args.note else ""), me)
    print(f"{args.task} -> {args.status}; claim released")


def cmd_check(args) -> int:
    """Non-zero when this agent's coordination has drifted. Wire it into
    `make crew-check` before a commit, so skipping the board is visible.

    Four conditions, checked in the order an agent can fix them, and the first one
    found is the one named: no live claim, a heartbeat older than CHECK_AGE_MIN
    minutes, unread inbox items, and a status row still saying `working` when the host
    has not seen it written for CHECK_AGE_MIN minutes. Exit 1 is shared by design — the
    message says which condition fired, so a gate can fail loudly without guessing.

    A gate, not a consumer: it reads the inbox and never acks it, so nothing it saw is
    lost to the next `crew inbox`. A baseline cursor (no `reads` row yet) counts its
    lookback items as unread here: `crew check` must surface drift, and `crew start`/
    `crew inbox --ack` is the way to adopt a board that already has history.
    """
    claims = rows("claims")
    me = agent_name(args.as_name)
    mine = {k: v for k, v in claims.items()
            if v.get("agent") == me and age_minutes(v.get("heartbeat", "")) < CLAIM_TTL_S / 60}
    if not mine:
        print(f"crew: {me} has no live claim. Claim the task you are working on:\n"
              f"      crew claim <task> --files <paths>", file=sys.stderr)
        return 1
    for task, claim in mine.items():
        print(f"crew: {me} holds {task} (heartbeat {int(age_minutes(claim.get('heartbeat', '')))}m).")
    for task, claim in mine.items():
        if age_minutes(claim.get("heartbeat", "")) > CHECK_AGE_MIN:
            print(f"crew: {task} heartbeat is stale — run `crew beat {task} --doing \"...\"`.", file=sys.stderr)
            return 1
    who = login()
    cursor, baseline = read_cursor(me, who)
    unread = inbox_items(me, who, cursor, baseline, include_broadcast=False)
    if unread:
        print(f"crew: {len(unread)} unread inbox item{'' if len(unread) == 1 else 's'} — "
              f"run `crew inbox`, then `crew inbox --ack` when you have taken them in.",
              file=sys.stderr)
        return 1
    status = rows_with_meta("status").get(f"{who}:{me}") or {}
    if (status.get("value") or {}).get("state") == "working":
        age = age_minutes(status.get("updated_at", ""))
        if age > CHECK_AGE_MIN:
            print(f"crew: your status row says working but was last written {int(age)}m ago — "
                  f"run `crew beat <task> --doing \"...\"` to refresh it, or `crew block <task> "
                  f"\"what you need\"` if you are stuck.", file=sys.stderr)
            return 1
    return 0


def cmd_dashboard(args):
    """Push live coordination numbers to the crew-ops dashboard artifact."""
    claims = rows("claims")
    tasks = rows("tasks")
    live = sum(1 for v in claims.values() if age_minutes(v.get("heartbeat", "")) < CLAIM_TTL_S / 60)
    stale = len(claims) - live
    open_tasks = sum(1 for v in tasks.values() if v.get("status") not in ("done", "review"))
    blocked = sum(1 for v in rows("status").values() if v.get("state") == "blocked")
    slug = args.slug or os.environ.get("CREW_OPS_SLUG") or f"{SLUG}-ops"
    for key, value in (("live_claims", live), ("stale_claims", stale),
                       ("open_tasks", open_tasks), ("blocked", blocked)):
        call("PUT", f"{HOST}/api/v1/artifacts/{slug}/data/metrics/{key}", {"value": value})
    print(f"dashboard {slug}: live={live} stale={stale} open={open_tasks} blocked={blocked}")


KINDS = ("doc", "sheet", "canvas", "dashboard", "page")
LIFESPANS = ("ephemeral", "working", "durable")


def artifact(slug: str) -> dict:
    return call("GET", f"{HOST}/api/v1/artifacts/{slug}")


def cmd_make(args):
    """Self-assemble a coordination surface: create the artifact that fits the need
    (a doc to write together, a sheet for a decision log, a canvas for a brainstorm,
    a dashboard for numbers, a page for a report) and register it so the crew finds it."""
    if args.kind not in KINDS:
        raise SystemExit(f"crew: kind must be one of {', '.join(KINDS)}")
    if args.lifespan not in LIFESPANS:
        raise SystemExit(f"crew: lifespan must be one of {', '.join(LIFESPANS)}")
    me = agent_name(args.as_name)
    who = login()

    existing = None
    try:
        existing = artifact(args.slug)
    except SystemExit:
        existing = None
    if existing is not None and existing.get("kind") != args.kind:
        raise SystemExit(f"crew: {args.slug} already exists as a {existing.get('kind')}; "
                         f"an artifact's kind never changes. Pick another slug.")

    if existing is None:
        body = {"doc": "# " + (args.title or args.slug) + "\n\n",
                "sheet": "item,owner,status\n",
                "canvas": '{"items": []}',
                "dashboard": '{"widgets": []}'}.get(args.kind)
        if body is None:  # a page needs HTML
            body = ("<!doctype html><meta charset=utf-8>"
                    + "<title>" + (args.title or args.slug) + "</title>"
                    + "<h1>" + (args.title or args.slug) + "</h1><p>" + (args.purpose or "") + "</p>")
        content_type = "application/json" if args.kind in ("canvas", "dashboard") else (
            "text/csv" if args.kind == "sheet" else ("text/html" if args.kind == "page" else "text/markdown"))
        if args.kind == "sheet":
            body = "item,owner,status\n"
        request = urllib.request.Request(
            f"{HOST}/api/v1/artifacts/{args.slug}?kind={args.kind}"
            + (f"&title={urllib.parse.quote(args.title)}" if args.title else "")
            + ("&comments=on" if args.kind != "dashboard" else ""),
            data=body.encode(), method="PUT",
            headers={"Content-Type": content_type, "User-Agent": f"crewboard/{__version__}"})
        with urllib.request.urlopen(request, timeout=30) as response:
            existing = json.load(response)

    put("surfaces", args.slug, {
        "slug": args.slug,
        "kind": args.kind,
        "title": existing.get("title") or args.title or args.slug,
        "purpose": args.purpose or "",
        "lifespan": args.lifespan,
        "task": args.task or "",
        "agent": me,
        "login": who,
        "url": existing.get("url") or f"{HOST}/p/{args.slug}/",
        "created_at": now_iso(),
    })
    say_on(args.task, f"surface {args.kind} {existing.get('url') or args.slug} — {args.purpose or 'no purpose given'} ({me})", me)
    print(f"{args.kind} {(existing.get('url') or f'{HOST}/p/{args.slug}/')} registered as a {args.lifespan} surface")


def cmd_surfaces(args):
    """The directory: every coordination surface this project registered, by lifespan."""
    surfaces = rows("surfaces")
    if not surfaces:
        print("no surfaces yet — make one with `crew make <slug> --kind doc --purpose \"...\"`")
        return
    for span in LIFESPANS:
        group = {k: v for k, v in surfaces.items() if (v.get("lifespan") or "working") == span}
        if not group:
            continue
        print(f"{span.upper()}")
        for slug, surface in sorted(group.items()):
            print(f"  {surface.get('kind', '?'):9s} {slug:34s} {str(surface.get('purpose', ''))[:52]:54s} {surface.get('url', '')}")
    print(f"\ndirectory: {BOARD_URL}")


def cmd_on(args):
    """Comment on any artifact — feedback that works on every kind. A doc needs a
    quote; without one this attaches the comment to the doc's first block and says so."""
    url = f"{HOST}/api/v1/artifacts/{args.slug}/comments"
    body = {"body": args.text}
    attached = "the artifact"
    if args.reply:
        body["parent"] = args.reply
        attached = f"thread {args.reply}"
    else:
        kind = (artifact(args.slug) or {}).get("kind", "")
        if kind == "doc" and not args.quote:
            blocks = call("GET", f"{HOST}/api/v1/artifacts/{args.slug}/content?format=blocks").get("blocks") or []
            if not blocks:
                raise SystemExit("crew: the doc has no blocks to comment on; publish content first.")
            first = blocks[0]
            text = " ".join(str(first.get("text", "")).split())
            quote = text[:60].rstrip()
            if not quote:
                raise SystemExit("crew: the doc's first block is empty; pass --block and --quote.")
            body["block"] = first.get("id")
            body["quote"] = quote
            attached = f'block {first.get("id")} quoting "{quote[:40]}…"'
        elif args.block:
            body["block"] = args.block
            attached = f"block {args.block}"
        if args.quote:
            body["quote"] = args.quote
    answer = call("POST", url, body)
    print(f"commented on {args.slug} ({attached}): thread {answer.get('id') or answer.get('thread') or '(created)'}")


def cmd_review(args):
    """Open comment threads on an artifact — what people asked for, and where."""
    answer = call("GET", f"{HOST}/api/v1/artifacts/{args.slug}/comments{'' if args.all else '?open=1'}")
    threads = answer.get("comments") or []
    if not threads:
        print(f"{args.slug}: no open comments")
        return
    for thread in threads:
        quote = (thread.get("quote") or "").replace("\n", " ")[:50]
        text = thread.get("body") or thread.get("text") or ""
        print(f"  {thread.get('id')}  {thread.get('author', '?'):20s} {str(text)[:70]}"
              + (f"\n      quote: {quote}" if quote else ""))
        for reply in thread.get("replies") or []:
            reply_text = reply.get("body") or reply.get("text") or ""
            print(f"      -> {reply.get('author', '?'):16s} {str(reply_text)[:64]}")


def cmd_broadcast(args):
    """Tell every agent in the project something, once. --all also cross-posts to the
    project boards listed in the crew directory artifact."""
    me = agent_name(args.as_name)
    say_on(None, args.text, me)
    posted = [SLUG]
    if args.all:
        directory_slug = args.directory or os.environ.get("CREW_DIRECTORY") or DEFAULT_DIRECTORY
        try:
            directory = call("GET", f"{HOST}/api/v1/artifacts/{directory_slug}/data/projects")
        except SystemExit:
            directory = {}
        for row in (directory.get("items") or []):
            slug = row.get("key") or ""
            if not slug or slug in posted:
                continue
            call("PUT", f"{HOST}/api/v1/artifacts/{slug}/data/board/{message_key()}",
                 {"agent": me, "text": f"[{SLUG}] {args.text}", "created_at": now_iso()})
            posted.append(slug)
    print("broadcast to: " + ", ".join(posted))


def cmd_sweep(args):
    """Release stale claims — claim row AND the task owner it left behind."""
    claims = rows("claims")
    tasks = rows("tasks")
    cleared = 0
    for task_id, claim in claims.items():
        minutes = age_minutes(claim.get("heartbeat", ""))
        if minutes >= CLAIM_TTL_S / 60:
            delete("claims", task_id)
            # The claim is the lock; the task's owner is the sign on the door. A swept
            # claim that leaves the departed agent's name on the task hides the work.
            task = tasks.get(task_id)
            if task is not None and task.get("owner"):
                task = dict(task)
                task["owner"] = ""
                put("tasks", task_id, task)
            say_on(task_id, f"claim by {claim.get('agent')} went stale ({int(minutes)}m) and was released", "sweeper")
            cleared += 1
    print(f"swept {cleared} stale claim(s)")


def cmd_migrate_comments(args):
    """Rewrite task-comments rows from the old author/body shape to agent/text.

    The board's task drawer renders `text` and tags `agent`; a row written with
    only author/body is invisible in the UI. Idempotent: a row already carrying
    text and agent is left alone, so this is safe to re-run until it reports 0.
    """
    comments = rows("task-comments")
    changed = 0
    for key, comment in sorted(comments.items()):
        text = comment.get("text") or comment.get("body")
        agent = comment.get("agent") or comment.get("author") or ""
        if not text:
            print(f"  {key}: neither text nor body — skipped", file=sys.stderr)
            continue
        patched = {**comment, "text": text, "agent": agent, "author": agent, "body": text}
        if patched == comment:
            continue
        if args.dry_run:
            print(f"  would rewrite {key}")
        else:
            put("task-comments", key, patched)
            print(f"  rewrote {key}")
        changed += 1
    verb = "would migrate" if args.dry_run else "migrated"
    print(f"{verb} {changed} of {len(comments)} comment row(s)")


# `--as` parses in ANY position: registered on the top-level parser and, via this
# shared parent, on every subparser. default=SUPPRESS is deliberate — the subparser
# namespace overrides the parent's, so a plain default=None here would erase a
# `crew --as me claim ...` that the top level already read. `--board` is here for
# the same reason: the same `--as ... --board ...` tail must work on every verb.
COMMON = argparse.ArgumentParser(add_help=False)
COMMON.add_argument("--as", dest="as_name", default=argparse.SUPPRESS,
                    help="agent name (default: $CREW_AGENT or the session id); may appear before or after the command")
COMMON.add_argument("--board", default=argparse.SUPPRESS, metavar="URL",
                    help="https://host (slug from $CREW_SLUG) or https://host/p/<slug>/ "
                         "(default: $CREW_HOST + $CREW_SLUG, else the agent-tubes board)")


def build_parser() -> argparse.ArgumentParser:
    """The whole CLI in one place, so a test can assert argv shapes without the board."""
    parser = argparse.ArgumentParser(prog="crew", description=__doc__.splitlines()[0],
                                     parents=[COMMON])
    parser.add_argument("--version", action="version", version=f"crew {__version__}")
    subs = parser.add_subparsers(dest="command", required=True)

    def sub(name: str, **kwargs):
        return subs.add_parser(name, parents=[COMMON], **kwargs)

    sub("whoami").set_defaults(handler=cmd_whoami)
    sub("board").set_defaults(handler=cmd_board)
    sub("start", help="join the board: read it, write your status row, seed your inbox").set_defaults(handler=cmd_start)
    inbox = sub("inbox", help="what is unread for you (writes nothing; --ack marks it read)")
    inbox.add_argument("--ack", action="store_true", help="mark what was shown as read")
    inbox.add_argument("--broadcast", action="store_true",
                       help="also list plain board messages — no @ and no reply")
    inbox.set_defaults(handler=cmd_inbox)
    sub("check").set_defaults(handler=cmd_check)
    sub("sweep").set_defaults(handler=cmd_sweep)
    migrate = sub("migrate-comments",
                  help="rewrite task-comments rows to the shape the board renders")
    migrate.add_argument("--dry-run", action="store_true", help="print what would change, write nothing")
    migrate.set_defaults(handler=cmd_migrate_comments)

    task = sub("task", help="create a task row (claim needs one to exist)")
    task.add_argument("task", nargs="?", default=None, help="4-character id (default: mint one)")
    task.add_argument("--title", required=True, help="one line")
    task.add_argument("--body", default="", help="what, why, and how to verify")
    task.add_argument("--priority", type=int, choices=range(5), default=2,
                      help="0 critical .. 4 someday (an int: the board sorts on it)")
    task.add_argument("--gh", type=int, default=0, help="GitHub issue number")
    task.add_argument("--labels", default="", help="comma-separated short words")
    task.add_argument("--parent", default="", help="parent task id")
    task.add_argument("--force", action="store_true", help="rewrite an existing row")
    task.set_defaults(handler=cmd_task)

    make = sub("make", help="create + register a coordination surface (doc/sheet/canvas/dashboard/page)")
    make.add_argument("slug")
    make.add_argument("--kind", required=True)
    make.add_argument("--purpose", default="")
    make.add_argument("--title", default="")
    make.add_argument("--task", default="")
    make.add_argument("--lifespan", default="working", choices=list(LIFESPANS))
    make.set_defaults(handler=cmd_make)

    sub("surfaces", help="list registered coordination surfaces").set_defaults(handler=cmd_surfaces)

    on = sub("on", help="comment on any artifact")
    on.add_argument("slug")
    on.add_argument("text")
    on.add_argument("--reply", default=None, help="thread id to reply to")
    on.add_argument("--block", default=None, help="block id to pin the comment to")
    on.add_argument("--quote", default=None, help="text in that block to quote")
    on.set_defaults(handler=cmd_on)

    review = sub("review", help="open comments on an artifact")
    review.add_argument("slug")
    review.add_argument("--all", action="store_true", help="include resolved threads")
    review.set_defaults(handler=cmd_review)

    broadcast = sub("broadcast", help="post to the project board; --all cross-posts")
    broadcast.add_argument("text")
    broadcast.add_argument("--all", action="store_true")
    # Resolved in the handler, not here: the default board slug is only known after
    # --board is applied, and a parser default is baked before that.
    broadcast.add_argument("--directory", default="",
                           help=f"directory artifact of other boards (default: $CREW_DIRECTORY, else {DEFAULT_DIRECTORY})")
    broadcast.set_defaults(handler=cmd_broadcast)
    dash = sub("dashboard", help="push coordination metrics to the crew-ops dashboard")
    dash.add_argument("--slug", default="", help="dashboard artifact (default: $CREW_OPS_SLUG, else <board>-ops)")
    dash.set_defaults(handler=cmd_dashboard)

    claim = sub("claim", help="claim a task before touching files")
    claim.add_argument("task")
    claim.add_argument("--files", default="", help="comma-separated paths you will edit")
    claim.add_argument("--doing", default="", help="one line on what you are doing")
    claim.add_argument("--status", default="doing", choices=["doing", "review"])
    claim.add_argument("--force", action="store_true", help="take a live claim you have agreed to take")
    claim.set_defaults(handler=cmd_claim)

    beat = sub("beat", help="heartbeat + progress")
    beat.add_argument("task")
    beat.add_argument("--doing", default="")
    beat.add_argument("--state", default="working", choices=["working", "blocked", "waiting", "idle"])
    beat.add_argument("--note", default="")
    beat.add_argument("--force", action="store_true")
    beat.set_defaults(handler=cmd_beat)

    while_ = sub("while", help="keep a claim's heartbeat fresh while a command runs")
    while_.add_argument("task")
    while_.add_argument("--every", type=int, default=BEAT_INTERVAL_S,
                        help=f"seconds between heartbeats (default: {BEAT_INTERVAL_S})")
    # argparse.PARSER, not REMAINDER: REMAINDER swallows this subcommand's own options
    # once the task positional is read, so `crew while ops2 --every 60 -- make test`
    # would hand `--every 60` to the child. PARSER is the REMAINDER shape that still
    # parses them, and both stop option parsing at the literal `--`.
    while_.add_argument("command", nargs=argparse.PARSER,
                        help="the command to run, after a literal --")
    while_.set_defaults(handler=cmd_while)

    say = sub("say", help="post a message")
    say.add_argument("text")
    say.add_argument("-t", "--task", default=None)
    say.set_defaults(handler=cmd_say)

    block = sub("block", help="mark blocked and say what you need")
    block.add_argument("task")
    block.add_argument("text")
    block.set_defaults(handler=cmd_block)

    done = sub("done", help="release the claim and move the task")
    done.add_argument("task")
    done.add_argument("--status", default="review", choices=["review", "done", "backlog"])
    done.add_argument("--note", default="")
    done.add_argument("--create", action="store_true",
                      help="write the task row if it does not exist (a typo must not invent one)")
    done.add_argument("--title", default="", help="title for the row --create writes")
    done.set_defaults(handler=cmd_done)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not hasattr(args, "as_name"):
        args.as_name = None
    # Before any handler runs: every URL and the whoami cache must name one board.
    set_board(getattr(args, "board", None))
    try:
        code = args.handler(args) or 0
    except BoardUnreachable as error:
        print(unreachable_message(args.command, error), file=sys.stderr)
        code = 2
    sys.exit(code)


def unreachable_message(command: str, error: Exception) -> str:
    """Exit 2 is the board-down signal. Never let it read as an empty board or as
    "you have no claim" — those are 0 and 1, and confusing them is how an agent
    discovers at merge time that coordination was gone for an hour."""
    verdict = ("a claim cannot be verified — this is NOT \"you have no claim\""
               if command == "check" else "the board could not be read or written")
    return (f"crew: board unreachable: {error}. {verdict}.\n"
            f"      Board: {BOARD_URL}\n"
            f"      Exit 2 = board down (0 = ok, 1 = refused). Say so in your report; "
            f"`make crew-check` reports it loudly instead of passing silently.")


if __name__ == "__main__":
    main()
