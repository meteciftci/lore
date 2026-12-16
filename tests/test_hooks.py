import http.client
import json
import socket
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from threading import Event, Thread

import pytest
import uvicorn
from starlette.testclient import TestClient

from lore.auth import token
from lore.config import Config
from lore.core.service import Service
from lore.server import create_app

STARTUP = {"session_id": "s-1", "hook_event_name": "SessionStart", "source": "startup"}


@contextmanager
def serving(tmp_path, seed=None):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = Config(tmp_path / "data", tmp_path / "state", port=port, search_mode="basic")
    service = Service(config)
    if seed:
        seed(service)
    app = create_app(config)
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, proxy_headers=False, ws="none")
    )
    thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    try:
        yield service, app, port, token(config.state_dir)
    finally:
        server.should_exit = True
        thread.join(5)
        listener.close()


@pytest.fixture
def hooked(tmp_path):
    with serving(tmp_path) as running:
        yield running


def post(port, event, body, secret, *, host=None, origin=None, method="POST"):
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    if host:
        headers["Host"] = host
    if origin:
        headers["Origin"] = origin
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    payload = body if isinstance(body, str) else json.dumps(body)
    connection.request(method, f"/hook/{event}", payload, headers)
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, data


def start(port, secret, agent="claude", cwd=None):
    body = {"agent": agent, **({"cwd": str(cwd)} if cwd else {})}
    status, data = post(port, "session-start", body, secret)
    return status, json.loads(data) if data else None


def text_of(payload):
    if "injectSteps" in payload:
        return payload["injectSteps"][0]["systemMessage"]["systemMessage"]
    return payload["hookSpecificOutput"]["additionalContext"]


def test_hook_requires_the_bearer_token(hooked):
    _, _, port, secret = hooked
    assert post(port, "session-start", {"agent": "claude"}, None)[0] == 401
    status, data = post(port, "session-start", {"agent": "claude"}, "x" * 43)
    assert (status, json.loads(data)) == (401, {"error": "Authentication required"})
    assert start(port, secret)[0] == 200


def test_hook_failures_lock_out_the_peer_like_mcp(hooked):
    _, _, port, secret = hooked
    for _ in range(5):
        assert post(port, "session-start", {"agent": "claude"}, "y" * 43)[0] == 401
    assert post(port, "session-start", {"agent": "claude"}, secret)[0] == 401


def test_hook_checks_host_and_origin_before_authentication(hooked):
    _, _, port, secret = hooked
    assert post(port, "session-start", {"agent": "claude"}, secret, host="evil.example")[0] == 421
    assert post(port, "session-start", {"agent": "claude"}, secret,
                origin="http://evil.example")[0] == 421
    assert post(port, "session-start", {"agent": "claude"}, None, host="evil.example")[0] == 421


def test_hook_rejects_bad_requests_without_traces(hooked):
    _, _, port, secret = hooked
    assert post(port, "unknown", {"agent": "claude"}, secret)[0] == 404
    assert post(port, "session-start", {"agent": "vim"}, secret)[0] == 400
    assert post(port, "session-start", {"agent": ["claude"]}, secret)[0] == 400
    assert post(port, "session-start", "not json", secret)[0] == 400
    assert post(port, "session-start", "[1]", secret)[0] == 400
    assert post(port, "session-start", "x" * 70000, secret)[0] == 413
    status, data = post(port, "session-start", {"agent": "claude"}, secret, method="GET")
    assert status == 405
    assert b"Traceback" not in data


def test_other_events_return_nothing(hooked):
    _, _, port, secret = hooked
    for event in ("user-prompt", "pre-compact", "session-end", "stop"):
        assert post(port, event, {"agent": "codex", "prompt": "hi"}, secret) == (204, b"")


def test_output_format_per_agent(hooked):
    _, _, port, secret = hooked
    for agent in ("claude", "codex"):
        _, payload = start(port, secret, agent)
        assert set(payload) == {"hookSpecificOutput"}
        assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert "Lore memory" in payload["hookSpecificOutput"]["additionalContext"]
    _, payload = start(port, secret, "agy")
    assert set(payload) == {"injectSteps"}
    assert set(payload["injectSteps"][0]) == {"systemMessage"}
    assert set(payload["injectSteps"][0]["systemMessage"]) == {"systemMessage"}
    assert "Lore memory" in text_of(payload)


def test_session_start_text_orders_pinned_first_and_hides_invisible_notes(tmp_path):
    project = tmp_path / "work" / "harbor"
    (project / ".git").mkdir(parents=True)
    other = tmp_path / "work" / "elsewhere"
    other.mkdir()
    hidden = []

    def seed(service):
        (tmp_path / "data" / "projects" / "harbor").mkdir(parents=True)
        service.create_note("Decide ledger", "decision", "Use a flat ledger.", project="harbor")
        service.create_note("Reply style", "preference", "Pinned shortest rule.", pinned=True)
        service.create_note("Private", "decision", "Hidden private lantern.", project="harbor",
                            visibility="private")
        old = service.create_note("Old", "decision", "Superseded lantern.", project="harbor")
        service.update_note(old.id, expected_revision=old.revision, status="superseded")
        trashed = service.create_note("Gone", "decision", "Trashed lantern.", project="harbor")
        service.forget(trashed.id, "test")
        service.create_note("Elsewhere", "decision", "Other lantern.", project="other")
        hidden.extend(["Hidden private lantern", "Superseded lantern", "Trashed lantern",
                       "Other lantern"])

    with serving(tmp_path, seed) as (_, _, port, secret):
        _, payload = start(port, secret, cwd=project)
        text = text_of(payload)
        assert "Lore context for harbor" in text
        assert text.index("Pinned records") < text.index("Pinned shortest rule.")
        assert text.index("Pinned shortest rule.") < text.index("Use a flat ledger.")
        assert text.index("Lore memory") < text.index("Lore context")
        assert not [item for item in hidden if item in text]
        _, general = start(port, secret, cwd=other)
        assert "Use a flat ledger." not in text_of(general)
        assert "Pinned shortest rule." in text_of(general)


def test_relative_cwd_is_ignored(hooked):
    _, _, port, secret = hooked
    status, payload = start(port, secret, cwd="relative/path")
    assert status == 200
    assert "General memory" in text_of(payload)


def test_slow_context_falls_back_to_empty_within_budget(hooked, monkeypatch):
    _, app, port, secret = hooked
    release = Event()
    monkeypatch.setattr("lore.hooks.BUDGET", 0.1)
    monkeypatch.setattr(app.state.lore, "get_context", lambda **kw: release.wait(5) and {})
    began = time.monotonic()
    assert post(port, "session-start", {"agent": "claude"}, secret) == (204, b"")
    assert time.monotonic() - began < 1
    release.set()


def test_failing_context_returns_empty_not_a_trace(hooked, monkeypatch):
    _, app, port, secret = hooked

    def broken(**kwargs):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(app.state.lore, "get_context", broken)
    assert post(port, "session-start", {"agent": "agy"}, secret) == (204, b"")


# Hook client ----------------------------------------------------------------------------


def run_hook(tmp_path, port, agent="claude", event="session-start", stdin=None, secret=None,
             state=None, env_extra=None):
    state = state or tmp_path / "state"
    command = [sys.executable, "-I", "-m", "lore.hook", agent, event, "--url",
               f"http://127.0.0.1:{port}", "--state-dir", str(state)]
    env = {"PATH": "/usr/bin:/bin", **(env_extra or {})}
    began = time.monotonic()
    done = subprocess.run(
        command, input=json.dumps(STARTUP if stdin is None else stdin), capture_output=True,
        text=True, timeout=10, env=env, check=False,
    )
    return done, time.monotonic() - began


def log_of(state):
    path = state / "hook.log"
    return path.read_text() if path.exists() else ""


def test_client_prints_the_server_answer_per_agent(hooked, tmp_path):
    _, _, port, secret = hooked
    state = tmp_path / "state"
    for agent in ("claude", "codex", "agy"):
        stdin = ({"conversationId": "c-9", "cwd": str(tmp_path)} if agent == "agy"
                 else {**STARTUP, "cwd": str(tmp_path)})
        done, took = run_hook(tmp_path, port, agent, stdin=stdin)
        assert done.returncode == 0
        assert done.stderr == ""
        payload = json.loads(done.stdout)
        assert "Lore memory" in text_of(payload)
        assert secret not in done.stdout
        assert took < 1.2
    assert secret not in log_of(state)


def test_client_maps_agent_fields_into_the_request(tmp_path):
    seen = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve():
        for _ in range(2):
            connection, _ = listener.accept()
            data = connection.recv(65536)
            seen.append(data)
            connection.sendall(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
            connection.close()

    thread = Thread(target=serve, daemon=True)
    thread.start()
    state = tmp_path / "state"
    state.mkdir()
    secret = "A" * 43
    (state / "mcp.token").write_text(secret)
    port = listener.getsockname()[1]
    stdin = {"conversationId": "c-7", "cwd": "/work", "lastUserInput": "hello",
             "transcriptPath": "/t.jsonl", "ignored": 1}
    done, _ = run_hook(tmp_path, port, "agy", "user-prompt", stdin=stdin)
    assert (done.stdout, done.returncode) == ("", 0)
    done, _ = run_hook(tmp_path, port, "claude", "session-start",
                       stdin={**STARTUP, "cwd": "/w", "prompt": "p", "transcript_path": "/x"})
    thread.join(5)
    first, second = (item.decode() for item in seen)
    assert first.startswith("POST /hook/user-prompt HTTP/1.1")
    assert f"Authorization: Bearer {secret}" in first
    assert json.loads(first.split("\r\n\r\n", 1)[1]) == {
        "agent": "agy", "event": "user-prompt", "session_id": "c-7", "cwd": "/work",
        "prompt": "hello", "transcript_path": "/t.jsonl"}
    assert json.loads(second.split("\r\n\r\n", 1)[1]) == {
        "agent": "claude", "event": "session-start", "session_id": "s-1", "cwd": "/w",
        "prompt": "p", "transcript_path": "/x"}
    assert log_of(state) == ""
    listener.close()


def test_client_with_server_down_prints_nothing_fast(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    secret = "B" * 43
    (state / "mcp.token").write_text(secret)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    done, took = run_hook(tmp_path, port)
    assert (done.stdout, done.stderr, done.returncode) == ("", "", 0)
    assert took < 1.2
    log = log_of(state)
    assert "connect" in log and secret not in log
    assert oct((state / "hook.log").stat().st_mode & 0o777) == "0o600"


def test_client_with_bad_or_missing_token_prints_nothing(hooked, tmp_path):
    _, _, port, _ = hooked
    state = tmp_path / "wrong"
    state.mkdir()
    (state / "mcp.token").write_text("C" * 43)
    done, _ = run_hook(tmp_path, port, state=state)
    assert (done.stdout, done.returncode) == ("", 0)
    assert "status-401" in log_of(state)
    assert "C" * 43 not in log_of(state)
    empty = tmp_path / "empty"
    empty.mkdir()
    done, _ = run_hook(tmp_path, port, state=empty)
    assert (done.stdout, done.returncode) == ("", 0)
    assert "no-token" in log_of(empty)


def test_client_token_from_environment(hooked, tmp_path):
    _, _, port, secret = hooked
    empty = tmp_path / "empty"
    empty.mkdir()
    done, _ = run_hook(tmp_path, port, state=empty, env_extra={"LORE_TOKEN": secret})
    assert "Lore memory" in text_of(json.loads(done.stdout))


def test_client_gives_up_on_a_silent_server(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "mcp.token").write_text("D" * 43)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    accepted = []
    Thread(target=lambda: accepted.append(listener.accept()), daemon=True).start()
    done, took = run_hook(tmp_path, port)
    assert (done.stdout, done.stderr, done.returncode) == ("", "", 0)
    assert 0.8 < took < 1.5
    assert "timeout" in log_of(state)
    listener.close()


def test_client_ignores_non_json_answers(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "mcp.token").write_text("E" * 43)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve():
        connection, _ = listener.accept()
        connection.recv(65536)
        connection.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\nConnection: close\r\n\r\nnot json!")
        connection.close()

    Thread(target=serve, daemon=True).start()
    port = listener.getsockname()[1]
    done, _ = run_hook(tmp_path, port)
    assert (done.stdout, done.returncode) == ("", 0)
    assert "bad-json" in log_of(state) or "JSONDecodeError" in log_of(state)
    listener.close()


def test_client_log_is_size_limited(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "hook.log").write_text("x" * 40000)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    run_hook(tmp_path, port)
    assert (state / "hook.log").stat().st_size < 200
    assert (state / "hook.log.1").stat().st_size == 40000


def test_client_usage_errors_and_headers_mode(hooked, tmp_path):
    _, _, port, secret = hooked
    done, _ = run_hook(tmp_path, port, agent="vim")
    assert (done.stdout, done.returncode) == ("", 0)
    command = [sys.executable, "-I", "-m", "lore.hook", "headers", "--state-dir",
               str(tmp_path / "state")]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    assert json.loads(done.stdout) == {"Authorization": f"Bearer {secret}"}
    missing = [*command[:-1], str(tmp_path / "none")]
    done = subprocess.run(missing, capture_output=True, text=True, check=False)
    assert (done.stdout, done.returncode) == ("", 0)


# Audit regressions ----------------------------------------------------------------------


def raw_exchange(port, head, chunks, secret):
    """Send a request with a hand-built body and return the status line of the answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall((head + f"Authorization: Bearer {secret}\r\n\r\n").encode())
        try:
            for chunk in chunks:
                s.sendall(chunk)
        except OSError:
            pass  # the server may answer and close before the upload ends
        s.settimeout(5)
        return s.recv(4096).split(b"\r\n", 1)[0].decode()


def test_chunked_body_over_the_limit_is_rejected(hooked):
    _, _, port, secret = hooked
    head = (f"POST /hook/session-start HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n")
    piece = b"a" * 8192
    chunks = [b"2000\r\n" + piece + b"\r\n"] * 40 + [b"0\r\n\r\n"]  # 320 KiB, no Content-Length
    assert " 413 " in raw_exchange(port, head, chunks, secret)
    body = b'{"agent": "claude"}'
    small = [f"{len(body):x}\r\n".encode() + body + b"\r\n", b"0\r\n\r\n"]
    assert " 200 " in raw_exchange(port, head, small, secret)  # small chunked bodies still work


def test_oversized_content_length_without_a_body_is_rejected(hooked):
    _, _, port, secret = hooked
    head = (f"POST /hook/session-start HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\nContent-Length: 99999999\r\n")
    assert " 413 " in raw_exchange(port, head, [], secret)


def count_connections(listener):
    seen = []

    def serve():
        listener.settimeout(2.5)
        try:
            while True:
                connection, _ = listener.accept()
                seen.append(connection.recv(65536))
                connection.close()
        except OSError:
            pass

    Thread(target=serve, daemon=True).start()
    return seen


def test_client_refuses_to_build_requests_from_unsafe_names(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "mcp.token").write_text("F" * 43)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    seen = count_connections(listener)
    port = listener.getsockname()[1]
    evil = "x HTTP/1.1\r\nHost: a\r\n\r\nPOST /mcp"
    for agent, event in (("claude", evil), ("claude", "UPPER"), ("claude", ""),
                         ("claude", "a" * 33), (evil, "session-start")):
        done, _ = run_hook(tmp_path, port, agent, event)
        assert (done.stdout, done.returncode) == ("", 0)
    done, _ = run_hook(tmp_path, port, env_extra={"LORE_TOKEN": "G" * 42 + "\r"})
    assert (done.stdout, done.returncode) == ("", 0)
    time.sleep(0.3)
    listener.close()
    assert seen == []


def test_client_does_not_wait_for_an_open_stdin(hooked, tmp_path):
    _, _, port, secret = hooked
    command = [sys.executable, "-I", "-m", "lore.hook", "claude", "session-start", "--url",
               f"http://127.0.0.1:{port}", "--state-dir", str(tmp_path / "state")]
    began = time.monotonic()
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        process.wait(timeout=4)  # stdin stays open: no EOF is ever sent
        output = process.stdout.read()
    finally:
        process.kill()
    assert process.returncode == 0
    assert time.monotonic() - began < 1.5
    assert "Lore memory" in text_of(json.loads(output))
    assert secret not in output


def test_client_with_garbage_stdin_still_gets_context(hooked, tmp_path):
    _, _, port, _ = hooked
    command = [sys.executable, "-I", "-m", "lore.hook", "claude", "session-start", "--url",
               f"http://127.0.0.1:{port}", "--state-dir", str(tmp_path / "state")]
    done = subprocess.run(command, input="{broken", capture_output=True, text=True, timeout=10,
                          check=False)
    assert (done.returncode, done.stderr) == (0, "")
    assert "General memory" in text_of(json.loads(done.stdout))


def test_background_registry_does_not_delay_hook_stdout(hooked, tmp_path, monkeypatch):
    _, _, port, _ = hooked
    entered, release = Event(), Event()

    def slow(*_args):
        entered.set()
        release.wait(5)

    monkeypatch.setattr("lore.core.session_registry.SessionRegistry.record", slow)
    try:
        done, _ = run_hook(tmp_path, port, stdin={**STARTUP, "cwd": str(tmp_path)})
        assert "Lore memory" in text_of(json.loads(done.stdout))
        assert entered.wait(2)
    finally:
        release.set()


def test_legacy_agent_diagnostics_get_context_without_creating_sessions(tmp_path):
    config = Config(tmp_path / "data", tmp_path / "state", search_mode="basic")
    app = create_app(config)
    secret = token(config.state_dir)
    registry = app.state.panel.session_registry
    with TestClient(app, base_url="http://127.0.0.1") as client:
        for agent in ("claude", "codex", "agy"):
            response = client.post(
                "/hook/session-start",
                json={"agent": agent, "session_id": "lore-test", "cwd": str(tmp_path)},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert response.status_code == 200
            assert "Lore context" in text_of(response.json())
    assert not registry.path.exists()


def test_session_start_records_all_client_ids_without_content(hooked, tmp_path):
    import sqlite3

    service, _, port, secret = hooked
    path = service.config.state_dir / "sessions.sqlite3"

    def assert_rows(expected):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    rows = db.execute("""
                        SELECT agent, session_id, first_seen, last_seen FROM sessions ORDER BY agent
                    """).fetchall()
                if expected(rows):
                    return rows
            except sqlite3.OperationalError:
                pass
            time.sleep(0.01)
        pytest.fail("Expected hook registry update")

    cwd = str(tmp_path)
    for agent in ("claude", "codex", "agy"):
        key = "conversationId" if agent == "agy" else "session_id"
        done, _ = run_hook(tmp_path, port, agent, stdin={
            key: "first", "cwd": cwd,
            "prompt": "sample-prompt", "lastUserInput": "sample-prompt",
            "transcript_path": "/sample-transcript", "transcriptPath": "/sample-transcript",
        })
        assert done.stdout
    initial = assert_rows(lambda rows: len(rows) == 3)
    assert [(agent, identifier) for agent, identifier, *_ in initial] == [
        ("agy", "first"), ("claude", "first"), ("codex", "first"),
    ]
    for source in ("resume", "compact"):
        done, _ = run_hook(tmp_path, port, stdin={
            **STARTUP, "session_id": "first", "source": source, "cwd": cwd,
        })
        assert done.stdout
        updated = assert_rows(lambda rows, last=initial[1][3]: len(rows) == 3 and rows[1][3] > last)
        assert updated[1][2] == initial[1][2]
        initial = updated
    for event, extra in (("session-start", {"context_only": True}), ("pre-compact", {})):
        post(port, event, {"agent": "claude", "cwd": cwd, "session_id": "sample-only", **extra}, secret)
    data = path.read_bytes()
    assert all(item not in data for item in (b"sample-prompt", b"sample-transcript", b"sample-only"))
