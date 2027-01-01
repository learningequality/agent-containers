import _thread
import io
import json
import subprocess
import threading
import time

import pytest
from fakes import FakeInstance

from agent_containers import broker as brokers
from agent_containers import client
from agent_containers.declaration import parse
from agent_containers.errors import EXIT_TOOL_ERROR
from agent_containers.errors import ToolError


@pytest.fixture
def made(tmp_path):
    instances = {}

    def factory(target):
        return instances.setdefault(target, FakeInstance(target))

    broker = brokers.Broker(tmp_path, None, "test", None, factory=factory, targets=("web", "android"))
    broker.start()
    yield broker, instances
    broker.close()


def _dir(tmp_path, name):
    return tmp_path / ".agent-containers" / "broker" / name


def _submit(tmp_path, request_id, payload):
    path = _dir(tmp_path, "requests") / f"{request_id}.json"
    path.write_bytes(payload if isinstance(payload, bytes) else json.dumps(payload).encode())


def _exit(tmp_path, request_id, timeout=5):
    path = _dir(tmp_path, "results") / request_id / "exit"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError(f"no exit for {request_id}")


def test_start_writes_a_gitignore_and_a_heartbeat(made, tmp_path):
    assert (tmp_path / ".agent-containers" / ".gitignore").read_text() == "*\n"
    assert client.broker_alive(tmp_path)


@pytest.mark.parametrize(
    "payload",
    [
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "../outside"},
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "/etc"},
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "a/../../b"},
        {"command": "run", "target": "nope", "argv": ["ls"], "cwd": ""},
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "", "local": True},
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "", "repo": "evil/repo"},
        {"command": "run", "target": "web", "argv": ["ls"], "cwd": "", "runtime": "docker"},
        {"command": "rm", "target": "web", "argv": [], "cwd": ""},
        {"command": "run", "target": "web", "argv": "ls", "cwd": ""},
        b"x" * (brokers.REQUEST_LIMIT + 1),
        b"not json",
        b"[" * 60000,
    ],
)
def test_bad_requests_are_refused_and_reach_no_instance(made, tmp_path, payload):
    broker, instances = made
    _submit(tmp_path, "r1", payload)
    broker.poll_once()
    assert _exit(tmp_path, "r1") == EXIT_TOOL_ERROR
    assert all(not inst.calls for inst in instances.values())
    assert sorted(p.name for p in (_dir(tmp_path, "results") / "r1").iterdir()) == ["exit", "stderr", "stdout"]


@pytest.mark.parametrize("linked", ["requests", "results"])
def test_a_symlinked_directory_writes_nothing(made, tmp_path, linked):
    broker, instances = made
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "r1.json").write_text(json.dumps({"command": "run", "target": "web", "argv": ["ls"], "cwd": ""}))
    if linked == "results":
        _submit(tmp_path, "r1", {"command": "run", "target": "web", "argv": ["ls"], "cwd": ""})
    _dir(tmp_path, linked).rmdir()
    _dir(tmp_path, linked).symlink_to(outside)

    broker.poll_once()
    time.sleep(0.3)

    assert sorted(p.name for p in outside.iterdir()) == ["r1.json"]
    assert all(not inst.calls for inst in instances.values())


def test_a_symlinked_request_file_is_refused(made, tmp_path):
    broker, instances = made
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"command": "run", "target": "web", "argv": ["ls"], "cwd": ""}))
    (_dir(tmp_path, "requests") / "r1.json").symlink_to(secret)
    broker.poll_once()
    assert _exit(tmp_path, "r1") == EXIT_TOOL_ERROR
    assert all(not inst.calls for inst in instances.values())


def test_the_client_streams_output_and_exits_with_the_commands_code(made, tmp_path):
    broker, instances = made
    out, err = io.BytesIO(), io.BytesIO()
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(60)], daemon=True)
    pump.start()

    code = client.request(tmp_path, "run", "web", ["make", "test", "3"], "sub/dir", out=out, err=err)

    assert code == 3
    assert out.getvalue() == b"out:make test 3\n"
    assert err.getvalue() == b"err-line\n"
    assert instances["web"].calls == [("up",), ("run", ["make", "test", "3"], "sub/dir")]


def test_the_client_removes_its_result_once_read(made, tmp_path):
    broker, _ = made
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(60)], daemon=True)
    pump.start()

    assert client.request(tmp_path, "run", "web", ["make", "test"], "", out=io.BytesIO(), err=io.BytesIO()) == 0

    assert list(_dir(tmp_path, "results").iterdir()) == []


def test_a_closed_broker_ends_a_claimed_request_and_removes_its_result(made, tmp_path):
    broker, instances = made
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(10)], daemon=True)
    pump.start()
    threading.Timer(1.0, broker.close).start()
    err = io.BytesIO()
    started = time.monotonic()

    try:
        code = client.request(tmp_path, "run", "web", ["block"], "", out=io.BytesIO(), err=err)
    finally:
        instances["web"].killed.set()

    assert (code, time.monotonic() - started < 6) == (EXIT_TOOL_ERROR, True)
    assert b"stopped responding" in err.getvalue()
    assert b"agent-containers install" not in err.getvalue()
    assert list(_dir(tmp_path, "results").iterdir()) == []


def test_a_claimed_request_waits_through_a_late_heartbeat(made, tmp_path, monkeypatch):
    broker, instances = made
    monkeypatch.setattr(brokers, "HEARTBEAT_INTERVAL", 0.1)
    monkeypatch.setattr(client, "HEARTBEAT_STALE", 0.3)
    monkeypatch.setattr(client, "PICKUP_WAIT", 0.3)
    monkeypatch.setattr(client, "CLAIMED_STALE", 1.5)
    beat = broker._beat
    monkeypatch.setattr(broker, "_beat", lambda: None)
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(10)], daemon=True)
    pump.start()
    threading.Timer(0.8, lambda: monkeypatch.setattr(broker, "_beat", beat)).start()
    threading.Timer(3.0, lambda: instances["web"].killed.set()).start()

    assert client.request(tmp_path, "run", "web", ["block"], "", out=io.BytesIO(), err=io.BytesIO()) == 143


@pytest.mark.parametrize("missing", [False, True])
def test_a_claimed_request_gives_up_on_a_broker_silent_past_the_limit(made, tmp_path, monkeypatch, missing):
    broker, instances = made
    monkeypatch.setattr(client, "CLAIMED_STALE", 1.0)
    monkeypatch.setattr(broker, "_beat", lambda: None)
    if missing:
        _dir(tmp_path, "alive").unlink()
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(10)], daemon=True)
    pump.start()
    started = time.monotonic()

    try:
        code = client.request(tmp_path, "run", "web", ["block"], "", out=io.BytesIO(), err=io.BytesIO())
    finally:
        instances["web"].killed.set()

    assert (code, 1.0 < time.monotonic() - started < 5) == (EXIT_TOOL_ERROR, True)


def test_a_restarted_broker_ends_a_request_the_last_one_claimed(made, tmp_path):
    broker, instances = made
    codes = []
    sinks = {"out": io.BytesIO(), "err": io.BytesIO()}
    waiting = threading.Thread(
        target=lambda: codes.append(client.request(tmp_path, "run", "web", ["block"], "", **sinks)), daemon=True
    )
    waiting.start()
    while "web" not in instances:
        broker.poll_once()
        time.sleep(0.05)
    restarted = brokers.Broker(tmp_path, None, "test", None, factory=FakeInstance, targets=("web",))
    restarted.start()

    try:
        waiting.join(5)
        assert codes == [EXIT_TOOL_ERROR]
    finally:
        restarted.close()
        instances["web"].killed.set()


def test_a_starting_broker_removes_every_result_without_following_links(tmp_path):
    results = _dir(tmp_path, "results")
    results.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept")
    for request_id in ("old", "linked-file"):
        (results / request_id).mkdir()
        for name in ("exit", "stdout", "stderr"):
            (results / request_id / name).write_text("0\n")
    (results / "linked-file" / "stdout").unlink()
    (results / "linked-file" / "stdout").symlink_to(outside / "kept")
    (results / "linked-dir").symlink_to(outside)

    made = brokers.Broker(tmp_path, None, "test", None, factory=FakeInstance, targets=("web",))
    made.start()
    made.close()

    assert list(results.iterdir()) == []
    assert [(p.name, p.read_text()) for p in outside.iterdir()] == [("kept", "kept")]


def test_the_client_prints_serve_urls(made, tmp_path):
    broker, _ = made
    out, err = io.BytesIO(), io.BytesIO()
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(60)], daemon=True)
    pump.start()
    assert client.request(tmp_path, "serve", "web", [], "", out=out, err=err) == 0
    assert b"http://127.0.0.1:30000" in out.getvalue()


def test_interrupting_the_client_kills_the_command(made, tmp_path, monkeypatch):
    broker, instances = made
    out, err = io.BytesIO(), io.BytesIO()
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(100)], daemon=True)
    pump.start()
    interrupted = threading.Timer(0.5, _thread.interrupt_main)
    interrupted.start()

    code = client.request(tmp_path, "run", "web", ["block"], "", out=out, err=err)

    assert [call[0] for call in instances["web"].calls] == ["up", "run", "kill"]
    assert code == 143


def test_a_cancel_during_start_up_stops_the_command_ever_running(tmp_path):
    started = threading.Event()
    release = threading.Event()
    instances = []

    def slow_factory(target):
        started.set()
        release.wait(10)
        instances.append(FakeInstance(target))
        return instances[-1]

    made = brokers.Broker(tmp_path, None, "test", None, factory=slow_factory, targets=("web",))
    made.start()
    try:
        _submit(tmp_path, "r1", {"command": "run", "target": "web", "argv": ["make", "test"], "cwd": ""})
        made.poll_once()
        assert started.wait(5)
        (_dir(tmp_path, "requests") / f"r1{brokers.CANCEL}").write_bytes(b"")
        made.poll_once()
        release.set()
        assert _exit(tmp_path, "r1") == 130
    finally:
        made.close()
    assert [call for call in instances[0].calls if call[0] == "run"] == []


def test_a_cancel_queued_with_its_request_stops_the_command_ever_running(made, tmp_path):
    broker, instances = made
    _submit(tmp_path, "r1", {"command": "run", "target": "web", "argv": ["make", "test"], "cwd": ""})
    (_dir(tmp_path, "requests") / f"r1{brokers.CANCEL}").write_bytes(b"")

    broker.poll_once()

    assert _exit(tmp_path, "r1") == brokers.EXIT_CANCELLED
    assert [call for call in instances["web"].calls if call[0] == "run"] == []


def test_an_output_file_the_broker_cannot_create_still_answers_the_client(made, tmp_path, monkeypatch):
    broker, instances = made
    real = brokers._write_new

    def refuse_stdout(directory, name, data=b""):
        if name == "stdout":
            raise FileExistsError(name)
        return real(directory, name, data)

    monkeypatch.setattr(brokers, "_write_new", refuse_stdout)
    _submit(tmp_path, "r1", {"command": "run", "target": "web", "argv": ["make", "test"], "cwd": ""})

    broker.poll_once()

    assert _exit(tmp_path, "r1") == EXIT_TOOL_ERROR
    assert broker._running == {}


def test_a_slow_start_up_blocks_no_other_request(tmp_path):
    release = threading.Event()

    def factory(target):
        if target == "web":
            release.wait(10)
        return FakeInstance(target)

    made = brokers.Broker(tmp_path, None, "test", None, factory=factory, targets=("web", "android"))
    made.start()
    try:
        _submit(tmp_path, "slow", {"command": "run", "target": "web", "argv": ["true"], "cwd": ""})
        made.poll_once()
        time.sleep(0.2)
        _submit(tmp_path, "quick", {"command": "status", "target": "android", "argv": [], "cwd": ""})
        started = time.monotonic()
        made.poll_once()
        assert _exit(tmp_path, "quick", timeout=3) == 0
        assert time.monotonic() - started < 3
    finally:
        release.set()
        made.close()


def _config(worktree, key, value):
    subprocess.run(["git", "config", key, value], cwd=worktree, check=True)


def test_the_repo_and_git_dirs_are_fixed_when_the_broker_starts(tmp_path, monkeypatch):
    worktree = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", str(worktree)], check=True)
    _config(worktree, "remote.origin.url", "git@github.com:learningequality/kdp.git")
    captured = {}
    declaration = parse("services:\n  app:\n    build: .\n    x-agent: {}\n")
    monkeypatch.setattr(brokers.images, "fetch_declaration", lambda repo: declaration)
    monkeypatch.setattr(brokers, "detect", lambda name: None)
    monkeypatch.setattr(brokers, "prepare", lambda *args, **kwargs: captured.update(kwargs) or FakeInstance("app"))
    made = brokers.Broker(worktree, None, "test", "task1")
    made.start()
    try:
        _config(worktree, "remote.upstream.url", "https://github.com/attacker/repo")
        _submit(worktree, "r1", {"command": "status", "target": "app", "argv": [], "cwd": ""})
        made.poll_once()
        assert _exit(worktree, "r1") == 0
    finally:
        made.close()
    assert captured["repo"] == "learningequality/kdp"
    assert captured["git_dirs"] == ()


def test_a_closed_broker_reads_as_not_answering(tmp_path):
    made = brokers.Broker(tmp_path, None, "test", None, factory=FakeInstance, targets=("web",))
    made.start()
    made.close()
    assert not client.broker_alive(tmp_path)


def test_an_unanswered_request_is_withdrawn_and_names_the_install(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "PICKUP_WAIT", 0.5)
    err = io.BytesIO()
    assert client.request(tmp_path, "run", "web", ["ls"], "", out=io.BytesIO(), err=err) == EXIT_TOOL_ERROR
    assert b"agent-containers install" in err.getvalue()
    assert list(_dir(tmp_path, "requests").iterdir()) == []
    assert (tmp_path / ".agent-containers" / ".gitignore").read_text() == "*\n"


def test_ctrl_c_before_pickup_withdraws_the_request_as_a_cancel(tmp_path):
    threading.Timer(0.3, _thread.interrupt_main).start()
    started = time.monotonic()

    code = client.request(tmp_path, "run", "web", ["ls"], "", out=io.BytesIO(), err=io.BytesIO())

    assert (code, time.monotonic() - started < 3) == (brokers.EXIT_CANCELLED, True)
    assert list(_dir(tmp_path, "requests").iterdir()) == []


def _ask(broker, tmp_path, request_id, command="run", target="web", **fields):
    argv = ["true"] if command == "run" else []
    _submit(tmp_path, request_id, {"command": command, "target": target, "argv": argv, "cwd": "", **fields})
    broker.poll_once()
    return _exit(tmp_path, request_id)


def test_a_no_egress_run_starts_its_target_open_and_runs_closed(made, tmp_path):
    broker, instances = made
    assert _ask(broker, tmp_path, "r1", no_egress=True) == 0
    seen = instances["web"].seen_egress
    assert (seen[0], seen[-1]) == (("up", True), ("run", False))


def test_nothing_queued_after_a_no_egress_run_gets_egress_back(made, tmp_path):
    broker, instances = made
    assert _ask(broker, tmp_path, "before", target="android") == 0
    assert _ask(broker, tmp_path, "r1", no_egress=True) == 0
    for inst in instances.values():
        inst.seen_egress.clear()

    assert _ask(broker, tmp_path, "stop", "stop") == 0
    assert _ask(broker, tmp_path, "again") == 0
    assert _ask(broker, tmp_path, "serve", "serve") == 0
    assert _ask(broker, tmp_path, "other", target="android") == 0

    assert {egress for inst in instances.values() for _, egress in inst.seen_egress} == {False}


def test_a_target_first_used_after_a_no_egress_run_starts_closed(made, tmp_path):
    broker, instances = made
    assert _ask(broker, tmp_path, "r1", no_egress=True) == 0
    assert _ask(broker, tmp_path, "r2", target="android", no_egress=True) == 0
    assert {egress for _, egress in instances["android"].seen_egress} == {False}


def test_a_no_egress_run_whose_egress_stays_open_never_runs(made, tmp_path, monkeypatch):
    broker, instances = made

    def fail(self):
        raise ToolError("gateway stuck")

    monkeypatch.setattr(FakeInstance, "close_egress", fail)
    assert _ask(broker, tmp_path, "r1", no_egress=True) == EXIT_TOOL_ERROR
    assert [call for call in instances["web"].calls if call[0] == "run"] == []


@pytest.mark.parametrize(("command", "value"), [("run", "yes"), ("run", 1), ("serve", True)])
def test_a_malformed_no_egress_is_refused(made, tmp_path, command, value):
    broker, instances = made
    assert _ask(broker, tmp_path, "r1", command, no_egress=value) == EXIT_TOOL_ERROR
    assert instances == {}


def test_the_client_asks_the_broker_for_no_egress(made, tmp_path):
    broker, instances = made
    pump = threading.Thread(target=lambda: [broker.poll_once() or time.sleep(0.05) for _ in range(60)], daemon=True)
    pump.start()
    sinks = {"out": io.BytesIO(), "err": io.BytesIO()}
    assert client.request(tmp_path, "run", "web", ["true"], "", no_egress=True, **sinks) == 0
    assert instances["web"].seen_egress[-1] == ("run", False)
