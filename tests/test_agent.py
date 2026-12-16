import pathlib
import re
import shutil
import subprocess

import pytest

from dockerfile_gen.agent import ERROR_AFTER, Agent
from dockerfile_gen.config import Config
from dockerfile_gen.gitops import Git
from dockerfile_gen.render import NotAnAgent, facts, render
from dockerfile_gen.state import State

BASE = "python:3.13-slim-trixie"
UNIT = """#!/usr/bin/env bash
UNIT=/etc/systemd/system/demo-agent.service
cat > "$UNIT" <<'EOF'
[Unit]
Description=Demo agent

[Service]
Type=simple
User=demo-agent
Group=demo-agent
Environment=STATE_PATH=/var/lib/demo-agent/state.json
EnvironmentFile=/etc/demo-agent/agent.env
WorkingDirectory=/opt/demo-agent/app
ExecStart=/opt/demo-agent/venv/bin/python -m demo_agent
StateDirectory=demo-agent
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
"""


def make_agent_repo(root: pathlib.Path, packages="python3 python3-venv rsync sudo openssh-server openssh-client ca-certificates"):
    (root / "deploy" / "lxc").mkdir(parents=True)
    (root / "demo_agent").mkdir()
    (root / "deploy" / "lxc" / "demo-agent-install").write_text(UNIT, newline="\n")
    (root / "deploy" / "lxc" / "bootstrap-agent.sh").write_text(
        f"apt-get update -qq\napt-get install -y -qq {packages} >/dev/null\n", newline="\n")
    (root / "requirements.txt").write_text("requests==2.34.2\n", newline="\n")
    (root / "demo_agent" / "__main__.py").write_text("print('hi')\n", newline="\n")
    (root / "demo_agent" / "config.py").write_text(
        'port = _int("AGENT_BUS_PORT", 8765)\nknown_hosts: str = "/etc/demo-agent/known_hosts"\n'
        'env_file = "/etc/demo-agent/agent.env"\n', newline="\n")


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True,
                   capture_output=True)


def remote_with(tmp_path, name, populate):
    """A bare repository at remotes/<name>.git whose main holds what populate() wrote."""
    bare = tmp_path / "remotes" / f"{name}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    work = tmp_path / "seed" / name
    work.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=work)
    populate(work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "init", cwd=work)
    git("push", "-q", str(bare), "main", cwd=work)
    return bare


def push_change(tmp_path, bare, change):
    edits = tmp_path / "edit"
    work = edits / str(len(list(edits.glob("*"))) if edits.exists() else 0)  # fresh clone each time
    git("clone", "-q", str(bare), str(work), cwd=tmp_path)
    change(work)
    git("commit", "-qam", "change", cwd=work)
    git("push", "-q", "origin", "main", cwd=work)


def show(bare, path):
    res = subprocess.run(["git", "show", f"main:{path}"], cwd=bare, capture_output=True, text=True)
    return res.stdout if res.returncode == 0 else None


class FakeOutbox:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)
        return True


def make_agent(tmp_path, repos=("me/demo",), clock=None):
    remotes = str(tmp_path / "remotes")
    cfg = Config(list(repos), work_dir=str(tmp_path / "work"), keys_dir=str(tmp_path / "keys"),
                 state_path=str(tmp_path / "state.json"), ssh_url=remotes + "/{repo}.git",
                 https_url=remotes + "/{repo}.git", public_grace_minutes=20)
    out = FakeOutbox()
    agent = Agent(cfg, Git(str(tmp_path / "kh")), State(cfg.state_path), out, clock or (lambda: 1000.0))
    return agent, out


# --- rendering ---

def test_render_follows_the_deployment_files(tmp_path):
    make_agent_repo(tmp_path)
    f = facts(tmp_path)
    assert (f.name, f.module, f.user, f.workdir) == ("demo-agent", "demo_agent", "demo-agent", "/opt/demo-agent/app")
    assert f.packages == ["ca-certificates", "openssh-client"]  # LXC-only packages dropped
    assert f.ports == [8765] and f.mounts == ["/etc/demo-agent/known_hosts"]  # env file isn't a mount
    assert f.state_dirs == ["/var/lib/demo-agent"] and f.env == {"STATE_PATH": "/var/lib/demo-agent/state.json"}
    out = render(f, BASE)
    df = out["Dockerfile"]
    assert f"FROM {BASE}" in df and "apt-get install -y --no-install-recommends ca-certificates openssh-client tzdata" in df
    assert "ARG PATCHED_AT=unknown" in df and " && apt-get -y full-upgrade \\" in df  # base OS patched every build
    assert 'CMD ["python", "-m", "demo_agent"]' in df and "USER demo-agent" in df and "EXPOSE 8765" in df
    assert 'VOLUME ["/var/lib/demo-agent"]' in df and "ENV STATE_PATH=/var/lib/demo-agent/state.json" in df
    assert "-v /path/to/known_hosts:/etc/demo-agent/known_hosts:ro" in df
    assert out[".dockerignore"].splitlines()[1:4] == ["*", "!requirements.txt", "!demo_agent/"]
    assert render(facts(tmp_path), BASE) == out  # deterministic
    assert "ENV TZ=UTC" in df and "ca-certificates openssh-client tzdata" in df
    est = render(f, BASE, "America/New_York")["Dockerfile"]
    assert "ENV TZ=America/New_York" in est and 'ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime' in est


def test_healthcheck_only_for_agents_with_a_health_module(tmp_path):
    make_agent_repo(tmp_path)
    assert "HEALTHCHECK" not in render(facts(tmp_path), BASE)["Dockerfile"]
    (tmp_path / "demo_agent" / "health.py").write_text("", newline="\n")
    f = facts(tmp_path)
    assert f.health and "demo_agent/health.py" in f.sources
    df = render(f, BASE)["Dockerfile"]
    assert 'HEALTHCHECK --interval=60s --timeout=15s --start-period=2m --retries=5 \\\n  CMD ["python", "-m", "demo_agent.health"]' in df
    assert df.index("HEALTHCHECK") < df.index("CMD [\"python\", \"-m\", \"demo_agent\"]")


def test_health_fails_when_a_loop_is_overdue_or_an_endpoint_is_down(tmp_path, monkeypatch):
    from dockerfile_gen import health

    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    assert health.check()[0] == ["nothing has checked in yet"]
    health.beat("main", 60)
    problems, fine = health.check()
    assert not problems and fine[0].startswith("main ran")
    health.beat("slow", -5)
    assert health.check()[0][0].startswith("slow: overdue by 5s")
    health.reset()
    health.beat("main", 60)
    health.endpoint("bus", "http://127.0.0.1:9/health")  # nothing listens on the discard port
    problems, _ = health.check(timeout=2)
    assert len(problems) == 1 and problems[0].startswith("bus: ")


def test_health_status_payload_reports_200_and_503(tmp_path, monkeypatch):
    from dockerfile_gen import health

    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    code, body = health.status_payload("demo-agent")
    assert code == 503
    assert body == {"ok": False, "agent": "demo-agent", "problems": ["nothing has checked in yet"], "checks": []}

    health.beat("repo watch", 60)
    code, body = health.status_payload("demo-agent")
    assert code == 200
    assert body["ok"] is True
    assert body["agent"] == "demo-agent"
    assert body["problems"] == []
    assert len(body["checks"]) == 1 and body["checks"][0].startswith("repo watch ran")

    health.beat("slow", -5)
    code, body = health.status_payload("demo-agent")
    assert code == 503
    assert body["ok"] is False
    assert len(body["problems"]) == 1 and body["problems"][0].startswith("slow: overdue by 5s")


def test_health_serve_responds_to_get_health_and_404(tmp_path, monkeypatch):
    import io
    import json
    from dockerfile_gen import health

    class _KeepBytesIO(io.BytesIO):
        def close(self):
            self.flush()

    class _FakeSocket:
        def __init__(self, raw_request: bytes):
            self.rfile = io.BytesIO(raw_request)
            self.wfile = _KeepBytesIO()

        def settimeout(self, _timeout):
            pass

        def makefile(self, mode, _bufsize=-1):
            return self.rfile if "r" in mode else self.wfile

        def sendall(self, data):
            self.wfile.write(data)

    def dispatch(srv, path: str, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
        sock = _FakeSocket(f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode())
        srv.RequestHandlerClass(sock, ("127.0.0.1", 12345), srv)
        head, body = sock.wfile.getvalue().split(b"\r\n\r\n", 1)
        lines = head.decode("ascii").split("\r\n")
        status = int(lines[0].split()[1])
        headers = {k.lower(): v for k, _, v in (ln.partition(": ") for ln in lines[1:])}
        return status, headers, body

    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))
    srv = health.serve(host="127.0.0.1", port=0, name="demo-agent")
    try:
        assert srv.allow_reuse_address is True
        assert srv.daemon_threads is True
        assert srv.server_address[1] > 0

        status, headers, raw = dispatch(srv, "/health")
        payload = json.loads(raw.decode("utf-8"))
        assert status == 503
        assert headers["content-type"] == "application/json"
        assert payload["ok"] is False and payload["agent"] == "demo-agent"

        status, headers, raw = dispatch(srv, "/health", method="HEAD")
        assert status == 503 and raw == b"" and int(headers["content-length"]) > 0

        health.beat("main", 60)
        status, headers, raw = dispatch(srv, "/health")
        payload = json.loads(raw.decode("utf-8"))
        assert status == 200
        assert payload["ok"] is True and payload["agent"] == "demo-agent"
        assert payload["problems"] == [] and len(payload["checks"]) == 1

        status, headers, raw = dispatch(srv, "/health", method="HEAD")
        assert status == 200 and raw == b"" and int(headers["content-length"]) > 0

        status, _, raw = dispatch(srv, "/health?x=1")
        assert status == 200 and json.loads(raw.decode("utf-8"))["ok"] is True

        status, _, raw = dispatch(srv, "/missing")
        assert status == 404 and json.loads(raw.decode("utf-8")) == {"error": "not found"}

        status, _, raw = dispatch(srv, "/missing", method="HEAD")
        assert status == 404 and raw == b""
    finally:
        srv.shutdown()
        srv.server_close()


def test_main_starts_health_server_unless_once_or_disabled(tmp_path, monkeypatch):
    import sys
    from dockerfile_gen import __main__ as main_mod, health

    monkeypatch.setenv("REPOS", "me/demo")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("KEYS_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("HEALTH_DIR", str(tmp_path / "health"))

    class StopLoop(BaseException):
        pass

    events = []
    orig_beat = health.beat
    monkeypatch.setattr(health, "beat", lambda loop, within: events.append(("beat", loop)) or orig_beat(loop, within))
    monkeypatch.setattr(health, "serve", lambda **kw: events.append(("serve", kw)))
    monkeypatch.setattr(main_mod.Git, "pin_github_host_keys", lambda self, extra=None: None)
    monkeypatch.setattr(main_mod.Agent, "cycle", lambda self: None)

    # Normal daemon startup with default HEALTH_PORT=8765 beats before serving.
    monkeypatch.delenv("HEALTH_PORT", raising=False)
    monkeypatch.setattr(main_mod.time, "sleep", lambda s: (_ for _ in ()).throw(StopLoop()))
    monkeypatch.setattr(sys, "argv", ["dockerfile_gen"])
    with pytest.raises(StopLoop):
        main_mod.main()
    assert events[:2] == [("beat", "repo watch"), ("serve", {"port": 8765, "name": "dockerfile"})]

    # Whitespace/empty HEALTH_PORT defaults cleanly; custom HEALTH_PORT parses cleanly.
    events.clear()
    monkeypatch.setenv("HEALTH_PORT", "   ")
    with pytest.raises(StopLoop):
        main_mod.main()
    assert [e for e in events if e[0] == "serve"] == [("serve", {"port": 8765, "name": "dockerfile"})]

    events.clear()
    monkeypatch.setenv("HEALTH_PORT", " 9123 ")
    with pytest.raises(StopLoop):
        main_mod.main()
    assert [e for e in events if e[0] == "serve"] == [("serve", {"port": 9123, "name": "dockerfile"})]

    # HEALTH_PORT=0 disables the server.
    events.clear()
    monkeypatch.setenv("HEALTH_PORT", "0")
    with pytest.raises(StopLoop):
        main_mod.main()
    assert [e for e in events if e[0] == "serve"] == []

    # --once does not start the server even when HEALTH_PORT > 0.
    events.clear()
    monkeypatch.setenv("HEALTH_PORT", "8765")
    monkeypatch.setattr(sys, "argv", ["dockerfile_gen", "--once"])
    main_mod.main()
    assert [e for e in events if e[0] == "serve"] == []

    # Invalid HEALTH_PORT values fail cleanly with SystemExit.
    for bad in ("abc", "-1", "65536"):
        monkeypatch.setenv("HEALTH_PORT", bad)
        with pytest.raises(SystemExit):
            main_mod.main()


def test_repo_without_an_agent_unit_is_not_an_agent(tmp_path):
    (tmp_path / "README.md").write_text("hi")
    with pytest.raises(NotAnAgent):
        facts(tmp_path)


# --- the agent against real git remotes ---

def test_commits_dockerfile_then_only_when_deployment_changes(tmp_path):
    bare = remote_with(tmp_path, "me/demo", make_agent_repo)
    agent, out = make_agent(tmp_path)
    agent.cfg.watch_public = False

    agent.cycle()
    assert "openssh-client" in show(bare, "Dockerfile") and show(bare, ".dockerignore")
    assert len(out.sent) == 1 and out.sent[0].title == "🐳 Updated .dockerignore, Dockerfile · demo"
    log = subprocess.run(["git", "log", "--format=%an %s", "main"], cwd=bare, capture_output=True, text=True).stdout
    assert log.splitlines()[0] == "Dockerfile agent Update .dockerignore and Dockerfile"

    agent.cycle()  # its own commit moved main: regenerates, finds nothing to change
    push_change(tmp_path, bare, lambda w: (w / "demo_agent" / "__main__.py").write_text("print('v2')\n"))
    agent.cycle()  # code changes reach the image through COPY; the Dockerfile stays as is
    assert len(out.sent) == 1

    push_change(tmp_path, bare, lambda w: (w / "deploy" / "lxc" / "bootstrap-agent.sh").write_text(
        "apt-get install -y -qq python3 openssh-client libpq5 ca-certificates\n", newline="\n"))
    agent.cycle()
    assert "ca-certificates libpq5 openssh-client" in show(bare, "Dockerfile")
    assert len(out.sent) == 2 and "+ && apt-get install -y --no-install-recommends ca-certificates libpq5" \
        in out.sent[1].markdown()


def test_a_new_template_regenerates_unchanged_repos(tmp_path):
    bare = remote_with(tmp_path, "me/demo", make_agent_repo)
    agent, out = make_agent(tmp_path)
    agent.cfg.watch_public = False
    agent.cycle()
    agent.cycle()
    assert len(out.sent) == 1
    agent.cfg.base_image = "python:3.14-slim-trixie"  # e.g. a new BASE_IMAGE, or an upgraded agent
    agent.__init__(agent.cfg, agent.git, agent.state, agent.outbox, agent.clock)
    agent.cycle()
    assert "FROM python:3.14-slim-trixie" in show(bare, "Dockerfile") and len(out.sent) == 2


def test_public_copy_checked_for_drift_after_a_grace_period(tmp_path):
    now = [1000.0]
    bare = remote_with(tmp_path, "me/demo", make_agent_repo)
    agent, out = make_agent(tmp_path, clock=lambda: now[0])
    agent.cfg.watch_public = False
    agent.cycle()  # private gets its Dockerfile

    def mirror(w):  # what the sync publishes: the private tree
        src = tmp_path / "mirror-src"
        shutil.rmtree(src, ignore_errors=True)
        git("clone", "-q", str(bare), str(src), cwd=tmp_path)
        shutil.copytree(src, w, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git"))

    pub = remote_with(tmp_path, "pub/demo", mirror)  # the public copy: same name, public owner
    agent.cfg.watch_public, agent.cfg.public_owner = True, "pub"
    sent = len(out.sent)
    agent.cycle()
    assert agent.state["public"] == {} and len(out.sent) == sent  # consistent

    push_change(tmp_path, pub, lambda w: (w / "deploy" / "lxc" / "bootstrap-agent.sh").write_text(
        "apt-get install -y -qq git\n", newline="\n"))  # someone edits the public copy directly
    agent.cycle()
    entry = agent.state["public"]["pub/demo"]
    assert len(entry["problems"]) == 2 and not entry["alerted"] and len(out.sent) == sent  # still in grace
    now[0] += 20 * 60
    agent.cycle()
    agent.cycle()
    assert len(out.sent) == sent + 1 and "out of step" in out.sent[-1].title  # reported once
    assert "overwritten by the next sync" in out.sent[-1].markdown()


def test_no_public_owner_means_no_public_checks(tmp_path):
    remote_with(tmp_path, "me/demo", make_agent_repo)
    agent, out = make_agent(tmp_path)
    agent.cfg.watch_public, agent.cfg.public_owner = True, ""
    for _ in range(ERROR_AFTER + 1):
        agent.cycle()
    assert agent.state["errors"] == {} and agent.state["public"] == {}


def test_private_only_repo_has_no_public_copy_checked(tmp_path):
    remote_with(tmp_path, "me/demo", make_agent_repo)  # and no public copy at all
    agent, out = make_agent(tmp_path)
    agent.cfg.private_only = ["me/demo"]
    for _ in range(ERROR_AFTER + 1):
        agent.cycle()
    assert agent.state["errors"] == {} and agent.state["public"] == {}
    assert show(tmp_path / "remotes" / "me" / "demo.git", "Dockerfile")  # the private repo still gets one


def test_errors_are_reported_once_after_repeated_failures_then_recovery(tmp_path):
    agent, out = make_agent(tmp_path, repos=("me/missing",))
    agent.cfg.watch_public = False
    for _ in range(ERROR_AFTER - 1):
        agent.cycle()
    assert out.sent == [] and agent.state["errors"]["me/missing"]["count"] == ERROR_AFTER - 1
    agent.cycle()
    agent.cycle()
    assert len(out.sent) == 1 and "can't keep the Dockerfile current" in out.sent[0].title
    remote_with(tmp_path, "me/missing", make_agent_repo)
    agent.cycle()
    assert agent.state["errors"] == {} and out.sent[-1].title == "✅ missing is working again"


def test_config_requires_private_repos(monkeypatch):
    monkeypatch.setenv("REPOS", "me/a, me/b")
    cfg = Config.from_env()
    assert cfg.repos == ["me/a", "me/b"] and cfg.key("me/a").endswith("a")
    assert cfg.public("me/a") is None and cfg.ssh_url == "git@github.com:{repo}.git" and cfg.git_host_key == ""
    monkeypatch.setenv("PUBLIC_OWNER", "pub")
    monkeypatch.setenv("GIT_SSH_URL", "ssh://git@192.0.2.5:2222/{repo}.git")
    monkeypatch.setenv("GIT_HOST_KEY", "[192.0.2.5]:2222 ssh-ed25519 AAAA")
    cfg = Config.from_env()
    assert cfg.public("me/a") == "pub/a" and cfg.ssh_url == "ssh://git@192.0.2.5:2222/{repo}.git"
    assert cfg.git_host_key == "[192.0.2.5]:2222 ssh-ed25519 AAAA"
    monkeypatch.setenv("REPOS", "me/a-copy")  # any name will do
    assert Config.from_env().repos == ["me/a-copy"]
    monkeypatch.setenv("GIT_SSH_URL", "ssh://git@192.0.2.5/no-placeholder.git")
    with pytest.raises(SystemExit):
        Config.from_env()
    monkeypatch.delenv("GIT_SSH_URL")
    monkeypatch.setenv("TIMEZONE", "America/New_York")
    assert Config.from_env().timezone == "America/New_York"
    monkeypatch.setenv("TIMEZONE", "EST5EDT/Nowhere")
    with pytest.raises(SystemExit):
        Config.from_env()
    monkeypatch.delenv("TIMEZONE")
    for bad in ("", "nope", "me/a/b"):
        monkeypatch.setenv("REPOS", bad)
        with pytest.raises(SystemExit):
            Config.from_env()


DEPLOY_WORKFLOWS = sorted(p for p in (pathlib.Path(__file__).resolve().parent.parent).rglob("deploy.yml")
                 if p.parent.name == "workflows" and not {".venv", ".git"} & set(p.parts))


@pytest.mark.parametrize("path", DEPLOY_WORKFLOWS, ids=lambda p: p.as_posix())
def test_deploy_renders_every_setting_it_is_given(path):
    wf = path.read_text(encoding="utf-8")
    step = wf.split("- name: Render agent.env", 1)[1].split("- name:", 1)[0]
    env_block, run_block = step.split("run: |", 1)
    given = set(re.findall(r"^\s+([A-Z_]+): \$\{\{ (?:vars|secrets)\.", env_block, re.M))
    written = set(re.findall(r"[A-Z_]+", re.search(r"for v in (.*?); do", run_block, re.S).group(1)))
    assert given - written == set(), f"passed to the step but never written to agent.env: {sorted(given - written)}"


def test_discord_posts_are_sent_under_the_agents_own_name(monkeypatch):
    import importlib
    from dockerfile_gen import notice

    monkeypatch.setenv("AGENT_NAME", "dockerfile")  # the deploy renders this; the package is dockerfile_gen
    notice = importlib.reload(notice)

    posted = []
    monkeypatch.setattr(notice, "_post_webhook", lambda url, payload: posted.append(payload) or True)
    url = "https://discord.com/api/webhooks/" + "1/fake-TOKEN"  # split so secret scanners don't flag it
    assert notice.Outbox([url]).send(notice.Message("hi"))
    notice.Outbox([url], username="Someone else").send(notice.Message("hi"))
    assert [p["username"] for p in posted] == ["dockerfile", "Someone else"]
    assert posted[0]["avatar_url"].endswith("/png/docker.png")
    monkeypatch.delenv("AGENT_NAME")
    importlib.reload(notice)
