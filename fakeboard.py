"""fakeboard — the artifact host's row API, served in this process for tests.

Test tooling only: crew.py never imports this, and nothing here ships. It exists so
a test can drive `crew` end to end (login, PUT, GET, DELETE) against real HTTP
instead of monkeypatching `crew.call`, which is the seam that hid "board down" and
404 behaviour from the tests for too long.

The store is one in-memory dict per collection. A write stamps `updated_at` and
`updated_by` the way the host does, so `rows_with_meta` has something to read. The
slug in the URL is ignored: `crew.set_board("http://127.0.0.1:<port>")` takes its
slug from $CREW_SLUG or the default, and the fake serves that one board whatever
the caller calls it.

    board = fakeboard.FakeBoard()
    board.start()
    try:
        crew.set_board(board.url)
        ...
    finally:
        board.stop()
        crew.set_board()
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ACCOUNT = "clint@example.com"
ROW_PREFIX = ("api", "v1", "artifacts")


def now_stamp() -> str:
    """The host's stamp shape: UTC ISO seconds plus Z, what `crew.parse_iso` reads."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class FakeBoard:
    """One board: `put()`/`delete()`/`rows()` from the test thread, HTTP for `crew`."""

    def __init__(self, account: str = ACCOUNT):
        self.account = account
        self._store: dict[str, dict[str, dict]] = {}
        self._lock = threading.Lock()
        self._server: _RowServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> FakeBoard:
        """Bind 127.0.0.1 on a free port and serve in a background thread."""
        self._server = _RowServer(("127.0.0.1", 0), _RowHandler, self)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        self._server = None
        self._thread = None

    @property
    def url(self) -> str:
        """`http://127.0.0.1:<port>` — the host half of what `--board` accepts."""
        assert self._server is not None, "start() the board before reading .url"
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def put(self, collection: str, key: str, value: dict,
            updated_by: str = "tester", stamp: str | None = None) -> None:
        """Seed a row as if someone else wrote it; `stamp` pins the host timestamp."""
        self._set(collection, key, value, updated_by, stamp or now_stamp())

    def delete(self, collection: str, key: str) -> None:
        self._drop(collection, key)

    def rows(self, collection: str) -> dict[str, dict]:
        """key -> {"value", "updated_at", "updated_by"} — what the host holds, not the wire shape."""
        return self._snapshot_by_key(collection)

    # The HTTP handler talks to these, so both threads share one lock-guarded store.

    def _set(self, collection: str, key: str, value: dict, updated_by: str, stamp: str) -> dict:
        row = {"value": dict(value or {}), "updated_at": stamp, "updated_by": updated_by}
        with self._lock:
            self._store.setdefault(collection, {})[key] = row
        return row

    def _get(self, collection: str, key: str) -> dict | None:
        with self._lock:
            row = self._store.get(collection, {}).get(key)
            return dict(row) if row is not None else None

    def _drop(self, collection: str, key: str) -> bool:
        """True when a row was there to remove — a missing row is a 404, not a no-op."""
        with self._lock:
            return self._store.get(collection, {}).pop(key, None) is not None

    def _snapshot(self, collection: str) -> list[dict]:
        """The host's `{"items": [...]}` entries, in key order so output is stable."""
        with self._lock:
            rows = self._store.get(collection, {})
            return [{"key": key, **row} for key, row in sorted(rows.items())]

    def _snapshot_by_key(self, collection: str) -> dict[str, dict]:
        with self._lock:
            rows = self._store.get(collection, {})
            return {key: dict(row) for key, row in sorted(rows.items())}


class _RowServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, board: FakeBoard):
        self.board = board
        super().__init__(address, handler)


class _RowHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _RowServer

    def do_GET(self):
        self._dispatch("GET")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def log_message(self, format, *args):
        """Keep test output pristine: a fake board has nothing worth logging."""

    def _dispatch(self, method: str):
        parts = [urllib.parse.unquote(segment)
                 for segment in urllib.parse.urlsplit(self.path).path.split("/") if segment]
        if parts == ["api", "v1", "whoami"]:
            if method != "GET":
                return self._send(405, {"error": f"{method} whoami is not supported"})
            return self._send(200, {"account": self.server.board.account})
        # /api/v1/artifacts/<slug>/data/<collection>[/<key>]
        if len(parts) in (6, 7) and tuple(parts[:3]) == ROW_PREFIX and parts[4] == "data":
            collection, key = parts[5], (parts[6] if len(parts) == 7 else None)
            return self._row_request(method, collection, key)
        return self._send(404, {"error": f"no route for {self.path}",
                                "hint": "the fake serves whoami and the row API only"})

    def _row_request(self, method: str, collection: str, key: str | None):
        board = self.server.board
        if key is None:
            if method != "GET":
                return self._send(405, {"error": f"{method} a whole collection is not supported"})
            return self._send(200, {"items": board._snapshot(collection)})
        if method == "GET":
            row = board._get(collection, key)
            if row is None:
                return self._send(404, {"error": f"no row {key!r} in {collection!r}",
                                        "hint": "the row was never written or was deleted"})
            return self._send(200, row)
        if method == "DELETE":
            if not board._drop(collection, key):
                return self._send(404, {"error": f"no row {key!r} in {collection!r}",
                                        "hint": "the row was never written or was deleted"})
            return self._send(200, {"deleted": key})
        body = self._read_body()
        if body is None:
            return self._send(400, {"error": "a PUT needs a JSON object body"})
        row = board._set(collection, key, body, board.account, now_stamp())
        return self._send(200, {"key": key, **row})

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length == 0:
            return None
        try:
            parsed = json.loads(self.rfile.read(length))
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None

    def _send(self, code: int, payload: dict):
        raw = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
