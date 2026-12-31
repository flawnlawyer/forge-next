"""Hostile text and requests that reach the trusted Python side (attack round, 2026-12-31)."""
import json
import socket
import struct
import sys
import time
import zlib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "api"))
from core_fakes import make_forge  # noqa: E402

from forge.cli._main import _table  # noqa: E402
from forge.config import redact  # noqa: E402
from forge.contracts.errors import CodeExtractionError  # noqa: E402
from forge.contracts.types import Candidate, GenerativeTask, SandboxResult  # noqa: E402
from forge.dashboard import start_in_thread  # noqa: E402
from forge.optimize.feedback import FeedbackLog  # noqa: E402
from forge.pipeline import extract_code  # noqa: E402
from forge.sandbox._png import _chunk, decode_png, encode_png  # noqa: E402

N = 400_000


@pytest.mark.parametrize("text", [
    "`" * N, "```js\n" + "\n" * N + "x\n```", "```\n" * (N // 4), "```~~~" * (N // 6), "<script " * (N // 8),
    "<script>" * (N // 8), "<script>" + "</script " * (N // 10), "<script" + " src" * (N // 5), "\n" * N,
    "```js\n;" + " " * N + "x"],
    ids=["backticks", "newlines", "fences", "mixed", "open-tags", "scripts", "close-tags", "src", "blank", "spaces"])
def test_extraction_time_grows_with_length_only(text):
    # The former expressions needed 10 s for 3,000 backticks; 400,000 characters now take about 0.1 s.
    t0 = time.perf_counter()
    try:
        extract_code(text)
    except CodeExtractionError:
        pass
    assert time.perf_counter() - t0 < 5


def test_empty_block_is_not_code_and_does_not_hide_the_next_one():
    assert extract_code("```js\n```\n```js\nconst a = 1;\n```") == "const a = 1;\n"


@pytest.mark.parametrize("key", ["cookie", "session_cookie", "private_key", "pat", "bearer", "passphrase", "token"])
def test_secret_names_are_masked(key):
    assert redact({"extra": {key: "S3CRET"}}) == {"extra": {key: "***"}}


def test_path_is_not_taken_for_a_secret():
    assert redact({"path": "x", "pattern": "y"}) == {"path": "x", "pattern": "y"}


@pytest.fixture
def server(tmp_path):
    f = make_forge(tmp_path)
    s, th = start_in_thread(f)
    yield s
    s.shutdown()
    s.server_close()
    th.join(5)
    f.close()


def _talk(port, data):
    out = b""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as c:
        try:
            c.sendall(data)
            while True:
                got = c.recv(65536)
                if not got:
                    break
                out += got
        except ConnectionError:       # refused because all places are taken
            pass
    return out


@pytest.mark.parametrize("head", [
    "POST /x HTTP/1.1\r\nHost: evil.example\r\nContent-Length: %d\r\n\r\n",
    "GET / HTTP/1.1\r\nHost: evil.example\r\nContent-Length: %d\r\n\r\n",
    "PUT / HTTP/1.1\r\nHost: evil.example\r\nContent-Length: %d\r\n\r\n",
    "POST /x HTTP/1.1\r\nHost: evil.example\r\nTransfer-Encoding: chunked\r\nX-Len: %d\r\n\r\n"])
def test_unread_body_is_never_the_next_request(server, head):
    inner = "GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    reply = _talk(server.port, (head % len(inner) + inner).encode())
    assert server.token.encode() not in reply and b" 200 " not in reply


def test_stalled_connections_are_limited_and_dropped(server, monkeypatch):
    monkeypatch.setattr(server.RequestHandlerClass, "timeout", 1)
    socks = [socket.create_connection(("127.0.0.1", server.port), timeout=10) for _ in range(server.max_connections + 8)]
    try:
        for s in socks:
            try:
                s.sendall(b"POST /x HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 60000\r\n\r\n")
            except OSError:
                pass        # already dropped
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if b"200 OK" in _talk(server.port, b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"):
                return
            time.sleep(0.2)
        pytest.fail("the dashboard did not recover from stalled connections")
    finally:
        for s in socks:
            s.close()


def test_table_shows_control_characters_instead_of_sending_them():
    out = _table([{"name": "a\x1b[2J\x9b1m\nb"}], ["name"])
    assert "\x1b" not in out and "\x9b" not in out and out.count("\n") == 1 and "\\x1b[2J" in out


def test_feedback_log_survives_a_lone_surrogate(tmp_path):
    stream, export = tmp_path / "x.jsonl", tmp_path / "y.jsonl"
    log = FeedbackLog(str(stream))
    log.append(GenerativeTask(id="t", prompt="p"),
               Candidate(id="c", task_id="t", prompt="p", code="", sandbox=SandboxResult(ok=False, page_errors=["bad \ud800 text"])))
    assert log.export_jsonl(str(export)) == 1
    for p in (stream, export):
        assert "bad ? text" in json.loads(p.read_text(encoding="utf-8"))["feedback"]


def test_png_that_unpacks_to_more_than_its_size_is_refused():
    good = encode_png(1, 1, b"\x01\x02\x03")
    assert decode_png(good).rgba == b"\x01\x02\x03\xff"
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    bomb = good[:8] + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(b"\x00" * 1_000_000)) + _chunk(b"IEND", b"")
    with pytest.raises(ValueError):
        decode_png(bomb)
