import os
import shutil
import threading
import time
import urllib.request

import pytest

from agent_containers import instance as instances
from agent_containers import runtime
from agent_containers.declaration import parse
from agent_containers.errors import ToolError

pytestmark = pytest.mark.live

DB = f"""
  db:
    image: {runtime.GATEWAY_IMAGE}
    command: ["python3", "-c", "import time, pathlib; time.sleep(3); pathlib.Path('/tmp/up').touch(); time.sleep(1e9)"]
    healthcheck:
      test: ["CMD-SHELL", "test -f /tmp/up"]
      interval: 1s
      retries: 60
"""

FIVE_HUNDRED = """import http.server as h
class H(h.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(500); self.end_headers(); self.wfile.write(b'boom-body')
h.HTTPServer(('', 8000), H).serve_forever()
"""


def _compose(serve="python3 -m http.server 8000", ready="{path: /, port: 8000, timeout: 60}", env="", db=DB):
    return f"""
services:{db}
  app:
    build: .
    environment: {{{env}}}
    x-agent:
      commands:
        serve: {serve!r}
      ports: {{"8000": {{env: APP_PORT}}}}
      state: /state
      ready: {ready}
"""


def _instance(rt, image, namespace, worktree, compose=None, name=None, repo=""):
    worktree.mkdir(parents=True, exist_ok=True)
    declaration = parse(compose or _compose())
    spec = instances.make_spec(rt, declaration, "app", worktree, image, instance=name, repo=repo)
    spec = runtime.Spec(**{**spec.__dict__, "names": runtime.Names(namespace, spec.names.instance)})
    return instances.Instance(rt, spec)


def _out(inst, *argv):
    result = inst.runtime.run(["exec", inst.spec.names.container("app"), *argv], what="exec", check=False, timeout=60)
    return result.returncode, result.stdout + result.stderr


def test_entrypoint_install_runs_before_the_first_run(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt")
    inst.up()
    assert inst.run(["test", "-f", "/tmp/installed"]) == 0


def test_run_exits_with_the_commands_code_in_the_requested_directory(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt")
    (tmp_path / "wt" / "platforms" / "android").mkdir(parents=True)
    inst.up()
    assert inst.run(["sh", "-c", "exit 7"]) == 7
    assert inst.run(["sh", "-c", 'test "$PWD" = /workspace/platforms/android'], cwd="platforms/android") == 0


def test_a_failing_entrypoint_fails_up_and_leaves_no_volume_it_created(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(env="FAIL_ENTRYPOINT: nope"))
    with pytest.raises(ToolError, match="entrypoint broke: nope"):
        inst.up()
    assert not rt.exists("volume", inst.spec.names.state)
    assert rt.labelled("container", {runtime.LABEL_NAMESPACE: namespace}) == []


def test_the_target_waits_for_every_sidecar_healthcheck(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt")
    inst.up()
    db = rt.run(["exec", inst.spec.names.container("db"), "test", "-f", "/tmp/up"], what="db", check=False)
    assert db.returncode == 0


def test_a_readiness_timeout_raises_with_the_serve_logs_tail(rt, test_image, namespace, tmp_path):
    compose = _compose(serve="echo serving-marker; sleep 1000", ready="{path: /, port: 8000, timeout: 3}", db="")
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    with pytest.raises(ToolError, match="serving-marker"):
        inst.serve()


def test_a_serve_command_that_changes_directory_and_exits_fails_at_once(rt, test_image, namespace, tmp_path):
    compose = _compose(serve="cd /tmp && exit 3", ready="{path: /, port: 8000, timeout: 60}", db="")
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    inst.up()
    started = time.monotonic()
    with pytest.raises(ToolError, match="rc=3"):
        inst.serve()
    assert time.monotonic() - started < 20


def test_a_ready_command_is_polled_until_it_exits_zero(rt, test_image, namespace, tmp_path):
    compose = _compose(
        serve="sleep 2 && touch /tmp/ready-now && sleep 1000",
        ready="{command: 'test -f /tmp/ready-now', timeout: 30}",
        db="",
    )
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    inst.up()
    started = time.monotonic()
    inst.serve()
    assert time.monotonic() - started >= 2
    assert _out(inst, "test", "-f", "/tmp/ready-now")[0] == 0


def test_serve_answers_on_the_printed_url(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(db=""))
    served = inst.serve()
    assert urllib.request.urlopen(served.urls[8000], timeout=10).status == 200
    assert served.log == ".agent-containers/app/serve.log"
    assert inst.serve().urls == served.urls


def test_a_5xx_body_lands_in_the_serve_log(rt, test_image, namespace, tmp_path):
    compose = _compose(serve="python3 server500.py", ready="{path: /, port: 8000, timeout: 8}", db="")
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    (tmp_path / "wt" / "server500.py").write_text(FIVE_HUNDRED)
    with pytest.raises(ToolError):
        inst.serve()
    assert "boom-body" in _out(inst, "cat", "/workspace/.agent-containers/app/serve.log")[1]


def test_two_concurrent_ups_on_a_cold_instance_create_it_once(rt, test_image, namespace, tmp_path):
    first = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(db=""))
    second = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(db=""))
    assert first.spec.host_ports != second.spec.host_ports
    errors = []

    def up(inst):
        try:
            inst.up()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=up, args=(inst,)) for inst in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(300)
    assert errors == []
    targets = rt.labelled("container", {runtime.LABEL_NAMESPACE: namespace, runtime.LABEL_ROLE: "target"})
    assert [t.state for t in targets] == ["running"]
    assert len(targets) == 1
    assert len((tmp_path / "wt" / ".installs").read_text().splitlines()) == 1


def test_two_concurrent_serves_start_the_command_once(rt, test_image, namespace, tmp_path):
    compose = _compose(serve="echo started >> starts; python3 -m http.server 8000", db="")
    first = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    second = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    first.up()
    errors = []

    def serve(inst):
        try:
            inst.serve()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=serve, args=(inst,)) for inst in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    assert errors == []
    assert (tmp_path / "wt" / "starts").read_text().splitlines() == ["started"]


def test_up_reuses_a_running_instance_and_fresh_recreates_it_keeping_volumes(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(db=""))
    inst.up()
    inst.run(["sh", "-c", "echo kept > /state/marker"])
    installed = _out(inst, "cat", "/tmp/installed")[1]
    inst.up()
    assert _out(inst, "cat", "/tmp/installed")[1] == installed
    inst.up(fresh=True)
    assert _out(inst, "cat", "/tmp/installed")[1] != installed
    assert _out(inst, "cat", "/state/marker")[1].strip() == "kept"


def test_stop_keeps_the_state_volume_and_purge_drops_it(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", _compose(db=""))
    inst.up()
    inst.stop()
    assert rt.labelled("container", {runtime.LABEL_NAMESPACE: namespace}) == []
    assert rt.exists("volume", inst.spec.names.state)
    inst.stop(purge=True)
    assert not rt.exists("volume", inst.spec.names.state)


def test_reap_removes_only_this_namespaces_instances_whose_worktree_is_gone(rt, test_image, namespace, tmp_path):
    gone = _instance(rt, test_image, namespace, tmp_path / "gone", _compose(db=""), name="gone")
    kept = _instance(rt, test_image, namespace, tmp_path / "kept", _compose(db=""), name="kept")
    other_ns = f"{namespace}x"
    other = _instance(rt, test_image, other_ns, tmp_path / "other", _compose(db=""), name="other")
    try:
        for inst in (gone, kept, other):
            inst.up()
        shutil.rmtree(tmp_path / "gone")
        shutil.rmtree(tmp_path / "other")

        reaped = instances.reap(rt, namespace)

        assert reaped == ["gone"]
        assert not rt.exists("volume", gone.spec.names.state)
        assert rt.running(kept.spec.names.container("app"))
        assert rt.running(other.spec.names.container("app"))
    finally:
        rt.remove({runtime.LABEL_NAMESPACE: other_ns}, volumes=True)


def test_a_symlink_planted_at_the_serve_log_leaves_its_target_untouched(rt, test_image, namespace, tmp_path):
    secret = tmp_path / "outside" / "secret"
    secret.parent.mkdir()
    secret.write_text("original")
    worktree = tmp_path / "wt"
    (worktree / ".agent-containers" / "app").mkdir(parents=True)
    (worktree / ".agent-containers" / "app" / "serve.log").symlink_to(secret)
    inst = _instance(rt, test_image, namespace, worktree, _compose(db=""))

    inst.serve()

    assert secret.read_text() == "original"


WORKTREE_SIDECAR = f"""
services:
  lod:
    image: {runtime.GATEWAY_IMAGE}
    command: ["python3", "-m", "http.server", "8081"]
    volumes: [lodhome:/lod]
  app:
    build: .
    x-agent:
      worktree_sidecars: [lod]
      ports: {{"lod:8081": {{env: LOD_PORT}}}}
volumes:
  lodhome:
"""


def test_a_worktree_sidecar_serves_the_worktree_and_writes_as_the_invoking_user(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", WORKTREE_SIDECAR)
    (tmp_path / "wt" / "bundle.js").write_text("from-the-worktree")
    inst.up()
    lod = inst.spec.names.container("lod")

    url = f"http://127.0.0.1:{inst.spec.host_ports['lod:8081']}/bundle.js"
    deadline = time.monotonic() + 30
    while True:
        try:
            body = urllib.request.urlopen(url, timeout=5).read().decode()
            break
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)
    assert body == "from-the-worktree"
    rt.run(["exec", lod, "sh", "-c", "echo hi > written-by-lod && echo home > /lod/written"], what="write")
    stat = (tmp_path / "wt" / "written-by-lod").stat()
    assert (stat.st_uid, stat.st_gid) == (os.getuid(), os.getgid())


@pytest.mark.parametrize(
    ("entrypoint", "command"),
    [
        ("""[sh, -c, 'printf "%s\\n" "$@" > /tmp/got; exec sleep infinity', sh, one]""", "[two, 'three four']"),
        ("[]", """[sh, -c, 'printf "one\\ntwo\\nthree four\\n" > /tmp/got; exec sleep infinity']"""),
    ],
)
def test_a_sidecars_entrypoint_runs_in_place_of_its_images(rt, test_image, namespace, tmp_path, entrypoint, command):
    compose = f"""
services:
  lod:
    image: {test_image}
    entrypoint: {entrypoint}
    command: {command}
    healthcheck: {{test: [CMD-SHELL, test -s /tmp/got], interval: 1s, retries: 30}}
  app:
    build: .
    x-agent: {{}}
"""
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    inst.up()
    lod = inst.spec.names.container("lod")
    assert rt.run(["exec", lod, "cat", "/tmp/got"], what="read").stdout == "one\ntwo\nthree four\n"
    assert rt.run(["exec", lod, "test", "-e", "/tmp/installed"], what="probe", check=False).returncode == 1


MOUNTPOINTS = f"""
services:
  lod:
    image: {runtime.GATEWAY_IMAGE}
    command: ["sleep", "infinity"]
    volumes: [lodhome:/workspace/lod/home]
  app:
    build: .
    volumes: [modules:/workspace/packages/app/node_modules]
    x-agent:
      state: /workspace/.state
      cache: /workspace/.cache
      worktree_sidecars: [lod]
volumes:
  lodhome:
  modules:
"""


def test_missing_mountpoints_in_the_worktree_belong_to_the_invoking_user(rt, test_image, namespace, tmp_path):
    worktree = tmp_path / "wt"
    inst = _instance(rt, test_image, namespace, worktree, MOUNTPOINTS, repo="org/repo")
    inst.up()
    made = ["packages", "packages/app", "packages/app/node_modules", ".state", ".cache", "lod", "lod/home"]
    owners = {path: ((worktree / path).stat().st_uid, (worktree / path).stat().st_gid) for path in made}
    assert owners == dict.fromkeys(made, (os.getuid(), os.getgid()))
    assert inst.run(["touch", "packages/app/node_modules/in-the-volume"]) == 0
    assert list((worktree / "packages" / "app" / "node_modules").iterdir()) == []


def test_a_symlink_at_a_mountpoint_leaves_its_target_untouched(rt, test_image, namespace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "packages").symlink_to(outside)
    (worktree / ".state").symlink_to(outside)
    inst = _instance(rt, test_image, namespace, worktree, MOUNTPOINTS, repo="org/repo")
    try:
        inst.up()
    except ToolError as refused_by_older_crun:
        assert "start app failed" in str(refused_by_older_crun)
    assert list(outside.iterdir()) == []


CACHED = """
services:
  app:
    build: .
    x-agent:
      cache: /cache
      state: /state
"""


def test_instances_of_one_repo_and_target_share_a_cache_that_purging_keeps(rt, test_image, namespace, tmp_path):
    first = _instance(rt, test_image, namespace, tmp_path / "one", CACHED, name="one", repo="org/repo")
    second = _instance(rt, test_image, namespace, tmp_path / "two", CACHED, name="two", repo="org/repo")
    other = _instance(rt, test_image, namespace, tmp_path / "three", CACHED, name="three", repo="org/other")
    first.up()
    assert first.run(["sh", "-c", "echo template > /cache/marker"]) == 0
    second.up()
    other.up()
    assert _out(second, "cat", "/cache/marker") == (0, "template\n")
    assert _out(other, "test", "-e", "/cache/marker")[0] != 0
    assert rt.exists("volume", first.spec.names.state)

    first.stop(purge=True)
    rt.remove({runtime.LABEL_NAMESPACE: namespace, runtime.LABEL_WORKTREE: str(second.spec.worktree)}, volumes=True)
    shutil.rmtree(tmp_path / "three")
    instances.reap(rt, namespace)

    assert rt.exists("volume", first.spec.cache)
    assert rt.exists("volume", other.spec.cache)
    assert not [i for i in (first, second, other) if rt.exists("volume", i.spec.names.state)]


SCOPED = f"""
services:
  db:
    image: {runtime.GATEWAY_IMAGE}
    command: ["sleep", "infinity"]
  redis:
    image: {runtime.GATEWAY_IMAGE}
    command: ["sleep", "infinity"]
  app:
    build: .
    depends_on: [db]
    x-agent: {{}}
"""


def test_a_target_starts_only_the_sidecars_it_depends_on(rt, test_image, namespace, tmp_path):
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", SCOPED)
    inst.up()
    started = rt.labelled("container", {runtime.LABEL_NAMESPACE: namespace, runtime.LABEL_ROLE: "sidecar"})
    assert [c.name for c in started] == [inst.spec.names.container("db")]


FETCH = "import urllib.request; print(urllib.request.urlopen('https://pypi.org/simple/pip/', timeout=20).status)"
REACH_DB = "import urllib.request; print(urllib.request.urlopen('http://db:5432/', timeout=5).status)"
HELD_TUNNEL = """import os, pathlib, socket
host, port = os.environ['HTTPS_PROXY'].removeprefix('http://').split(':')
tunnel = socket.create_connection((host, int(port)))
tunnel.sendall(b'CONNECT pypi.org:443 HTTP/1.1\\r\\n\\r\\n')
assert b' 200 ' in tunnel.recv(4096)
pathlib.Path('/tmp/tunnel').write_text('open')
try:
    tunnel.recv(1)
except ConnectionError:
    pass
pathlib.Path('/tmp/tunnel').write_text('closed')
"""
HTTP_DB = f"""
  db:
    image: {runtime.GATEWAY_IMAGE}
    command: ["python3", "-m", "http.server", "5432"]
"""


def _until(inst, argv, wanted):
    deadline = time.monotonic() + 15
    while (seen := _out(inst, *argv)[1].strip()) != wanted:
        assert time.monotonic() < deadline, seen
        time.sleep(0.5)


def test_closing_egress_cuts_the_network_but_not_sidecars_ports_or_the_target(rt, test_image, namespace, tmp_path):
    compose = _compose(db=HTTP_DB).replace("x-agent:", "x-agent:\n      hosts: [pypi.org]")
    inst = _instance(rt, test_image, namespace, tmp_path / "wt", compose)
    served = inst.serve()
    installed = _out(inst, "cat", "/tmp/installed")
    assert _out(inst, "python3", "-c", FETCH) == (0, "200\n")
    rt.run(["exec", "-d", inst.container, "python3", "-c", HELD_TUNNEL], what="tunnel")
    _until(inst, ["cat", "/tmp/tunnel"], "open")

    inst.close_egress()

    code, output = _out(inst, "python3", "-c", FETCH)
    assert code != 0 and "403" in output
    _until(inst, ["cat", "/tmp/tunnel"], "closed")
    assert urllib.request.urlopen(served.urls[8000], timeout=10).status == 200
    assert _out(inst, "python3", "-c", REACH_DB) == (0, "200\n")
    assert _out(inst, "cat", "/tmp/installed") == installed
