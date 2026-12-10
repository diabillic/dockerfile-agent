import ast
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_agent_deploy_security_guards():
    script = _read("deploy/docker-host/agent-deploy")

    # (a) Rejects SUDO_USER=deploy when /etc/agents/$NAME.extra exists, before staging/build/run.
    sudo_guard = re.search(
        r'SUDO_USER.*?==\s*"deploy".*?/etc/agents/\$NAME\.extra.*?exit\s+[12]',
        script,
        re.S,
    )
    assert sudo_guard is not None, "must reject SUDO_USER=deploy when /etc/agents/$NAME.extra exists"
    build_pos = script.index("docker build")
    assert sudo_guard.start() < build_pos

    # (b) Root-only staging for /var/lib/agents-staging/$NAME when SUDO_USER is empty;
    #     deploy-staged files copied via runuser -u deploy into mktemp -d with symlink rejection
    #     before reading agent.env / deploy.env / Dockerfile or building.
    assert "/var/lib/agents-staging/$NAME" in script
    assert "SUDO_USER" in script and "mktemp -d" in script and "runuser -u deploy" in script
    assert re.search(r"find\b.*-type\s+l", script), "must reject symlinks in staged files"
    assert re.search(r"KIND.*==.*app.*/var/lib/agents-staging/", script, re.S), (
        "must reject KIND=app unless staged from /var/lib/agents-staging/"
    )
    copy_pos = script.index("runuser -u deploy")
    env_install_pos = script.index('install -m 600 "$STAGE/agent.env" "/etc/agents/$NAME.env"')
    assert copy_pos < build_pos < env_install_pos
    assert script.index("-type l") < build_pos

    # (c) Enforces non-root USER (rejects empty/0/root unless allow_root=true in .extra),
    #     handles numeric uid:gid without appending trailing ':', and validates VOLUME paths.
    assert "allow_root=true" in script
    assert re.search(r"USER must be non-root|non-root", script)
    assert '"$user:"' not in script, "trailing ':' breaks numeric uid:gid specs like 1000:1000"
    assert "^/[A-Za-z0-9._/-]+$" in script
    assert "*..*" in script or r"\.\." in script

    # (d) Never runs $IMAGE's own binary via --user 0 --entrypoint chown; sets ownership on
    #     the host volume mountpoint instead.
    assert "--entrypoint chown" not in script
    assert "--user 0" not in script
    assert "docker volume inspect -f '{{.Mountpoint}}'" in script
    assert "chown" in script

    # (e) Drops capabilities and sets no-new-privileges for KIND=agent.
    assert "--cap-drop=ALL" in script
    assert "--security-opt=no-new-privileges:true" in script


def test_agent_redeploy_discovers_root_staging(tmp_path, monkeypatch):
    script = _read("deploy/docker-host/agent-redeploy")
    match = re.search(r"python3 - \"\$STATUS\" <<'EOF'\n(.*?)\nEOF", script, re.S)
    assert match is not None, "expected embedded python3 block in agent-redeploy"
    py_src = match.group(1)
    ast.parse(py_src)  # must be syntactically valid Python

    assert "/var/lib/agents-staging" in py_src, "agent-redeploy must discover apps in /var/lib/agents-staging"
    assert "/home/deploy/staging" in py_src

    # Execute the discovery & redeploy loop against temp staging directories.
    root_stage = tmp_path / "var_lib_agents_staging"
    deploy_stage = tmp_path / "home_deploy_staging"
    deploy_stage.mkdir()
    (deploy_stage / "demo-agent").mkdir()
    (deploy_stage / "demo-agent" / "deploy.env").write_text("KIND=agent\n", encoding="utf-8")
    (deploy_stage / "BadName").mkdir()
    (deploy_stage / "BadName" / "deploy.env").write_text("KIND=agent\n", encoding="utf-8")
    root_stage.mkdir()
    (root_stage / "uptime-kuma").mkdir()
    (root_stage / "uptime-kuma" / "deploy.env").write_text("KIND=app\n", encoding="utf-8")
    # Duplicate entry in deploy_stage must not cause duplicate deploys.
    (deploy_stage / "uptime-kuma").mkdir()
    (deploy_stage / "uptime-kuma" / "deploy.env").write_text("KIND=app\n", encoding="utf-8")
    # Root-only app in /var/lib/agents-staging.
    (root_stage / "only-root").mkdir()
    (root_stage / "only-root" / "deploy.env").write_text("KIND=app\n", encoding="utf-8")

    patched = py_src.replace('"/var/lib/agents-staging"', repr(str(root_stage))).replace(
        '"/home/deploy/staging"', repr(str(deploy_stage))
    )
    status_file = tmp_path / "status.json"
    calls = []

    class FakeProc:
        returncode = 0
        stdout = "ok\n"
        stderr = ""

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: calls.append(cmd) or FakeProc())
    monkeypatch.setattr(sys, "argv", ["agent-redeploy", str(status_file)])
    exec(compile(patched, "agent-redeploy", "exec"), {})

    assert calls == [
        ["/usr/local/sbin/agent-deploy", "demo-agent"],
        ["/usr/local/sbin/agent-deploy", "only-root"],
        ["/usr/local/sbin/agent-deploy", "uptime-kuma"],
    ]

    # Also must not crash when /var/lib/agents-staging does not exist yet.
    import shutil

    shutil.rmtree(root_stage)
    calls.clear()
    exec(compile(patched, "agent-redeploy", "exec"), {})
    assert calls == [
        ["/usr/local/sbin/agent-deploy", "demo-agent"],
        ["/usr/local/sbin/agent-deploy", "uptime-kuma"],
    ]


def test_deploy_app_stages_in_root_owned_dir():
    script = _read("deploy/deploy-app.sh")
    assert "/var/lib/agents-staging/$APP" in script
    assert re.search(r"install -d -m 0?700 -o root -g root /var/lib/agents-staging", script)
    assert "/home/deploy/staging" not in script
    assert "deploy:deploy" not in script
    assert (
        '(cd "$tmp/context" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha1sum | sha1sum | cut -c1-40)'
        in script
    )
    assert 'cat "$tmp/context/"*' not in script


def test_docker_host_and_provision_validate_hostkey_and_ip():
    ip_re = r"^([0-9]{1,3}\.){3}[0-9]{1,3}$"
    hk_re = r"^ssh-ed25519 [A-Za-z0-9+/=]+$"

    for rel in ("deploy/docker-host.sh", "deploy/provision.sh"):
        script = _read(rel)
        assert ip_re in script or r"^([0-9]{1,3}\.){3}[0-9]{1,3}$" in script, f"{rel} missing strict IPv4 regex"
        assert hk_re in script or r"^ssh-ed25519\ [A-Za-z0-9+/=]+$" in script, (
            f"{rel} missing strict ed25519 hostkey regex"
        )
        # Must not interpolate $ip $hostkey or $AIP $hostkey inside a remote sh -c command string.
        assert not re.search(r"sh -c .*(\$ip|\$AIP).*\$hostkey", script), (
            f"{rel} must pass known_hosts lines over stdin instead of remote shell interpolation"
        )
        assert re.search(r"printf\s+'%s %s\\n'.*\|\s*ssh\b", script), (
            f"{rel} must pipe known_hosts line to ssh via stdin"
        )

    # Verify the exact regex semantics on valid and malicious inputs.
    assert re.fullmatch(ip_re, "192.0.2.21")
    for bad_ip in ("192.0.2.21; id", "192.0.2.21\n1.2.3.4", "192.0.2.21' && id '", ""):
        assert not re.fullmatch(ip_re, bad_ip)

    assert re.fullmatch(hk_re, "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI1234567890+/=")
    for bad_hk in (
        "ssh-ed25519 AAAA'; rm -rf /",
        "ssh-ed25519 AAAA extra-comment",
        "ssh-rsa AAAAB3NzaC1yc2E",
        "ssh-ed25519 AAAA\nfoo",
    ):
        assert not re.fullmatch(hk_re, bad_hk)


def test_bootstrap_docker_host_firewalls_port_allow_on_input():
    script = _read("deploy/docker-host/bootstrap-docker-host.sh")
    nft_block = re.search(r"table inet docker_api \{.*?^\s*\}", script, re.S | re.M)
    assert nft_block is not None, "missing table inet docker_api generation block"
    body = nft_block.group(0)

    # Single chain input block covering both DOCKER_API_ALLOW and PORT_ALLOW.
    assert body.count("chain input {") == 1, "must emit exactly one chain input block"
    input_section = body.split("chain input {", 1)[1]
    if "chain forward {" in input_section:
        input_section = input_section.split("chain forward {", 1)[0]

    assert "PORT_ALLOW" in input_section, "chain input must cover PORT_ALLOW ports"
    assert "ip saddr" in input_section
    assert "meta nfproto ipv6" in input_section or "ip6" in input_section
    assert "tcp dport $port drop" in input_section


def test_docker_socket_proxy_defaults_to_loopback_allow_from():
    df = _read("deploy/apps/docker-socket-proxy/Dockerfile")
    assert 'ALLOW_FROM="127.0.0.1/32 ::1/128"' in df
    assert "0.0.0.0/0" not in df
    assert "::/0" not in df


def _bash_extra_ci_ok(tmp_path, content, name="demo-app"):
    import shutil

    bash = shutil.which("bash")
    if not bash:
        import pytest

        pytest.skip("bash not available")
    script = _read("deploy/docker-host/agent-deploy")
    fn = re.search(r"^extra_ci_ok\(\) \{\n.*?^\}\n", script, re.S | re.M).group(0)
    extra = tmp_path / "x.extra"
    extra.write_text(content, encoding="utf-8", newline="\n")
    (tmp_path / "t.sh").write_text(
        "stat() { echo 0; }\n" + fn + f'extra_ci_ok "{extra.as_posix()}" {name}\n', encoding="utf-8", newline="\n"
    )
    r = subprocess.run([bash, (tmp_path / "t.sh").as_posix()], capture_output=True, text=True)
    return r.returncode == 0


def test_extra_ci_deploy_opt_in(tmp_path):
    ok = (
        "ci_deploy=true\nhostname=homelab\nhost=a.example:10.0.0.5\n"
        "mount=/etc/agents/demo-app/ca.pem:/etc/ca.pem:ro\nmount=/etc/agents/demo-app.conf:/c:ro\n"
    )
    assert _bash_extra_ci_ok(tmp_path, ok)
    assert not _bash_extra_ci_ok(tmp_path, ok.replace("ci_deploy=true\n", ""))  # no opt-in
    for bad in (
        "network=kuma\n",
        "allow_root=true\n",
        "mount=/var/run/docker.sock:/var/run/docker.sock:ro\n",
        "mount=/etc/agents/demo-app/a:/a\n",  # rw
        "mount=/etc/agents/demo-app/../x:/a:ro\n",
        "mount=/etc/agents/other/a:/a:ro\n",
        "mount=/etc/agents/demo-appx/a:/a:ro\n",
    ):
        assert not _bash_extra_ci_ok(tmp_path, "ci_deploy=true\n" + bad), bad


def test_agent_deploy_lock_rollback_and_legacy_staging():
    script = _read("deploy/docker-host/agent-deploy")
    lock = script.index('exec 9>"/run/agent-deploy-$NAME.lock"')
    assert script.index("bad name") < lock < script.index("flock 9") < script.index("docker build")
    # docker run failure after the rename restores the previous container.
    run = script.index('if ! docker run -d "${args[@]}" "$IMAGE"')
    block = script[run : script.index("sleep 20")]
    assert 'docker rm -f "$NAME"' in block and 'docker rename "$NAME-prev" "$NAME"' in block
    assert 'docker start "$NAME"' in block and "exit 1" in block
    # root run falls back to the old deploy staging with a warning.
    assert "LEGACY_STAGE=1" in script and "re-stage it with deploy-app.sh" in script
    assert "$LEGACY_STAGE == 0" in script


def test_pin_github_host_keys_reuses_existing_file(tmp_path, monkeypatch):
    from dockerfile_agent import gitops

    kh = tmp_path / "known_hosts"
    kh.write_text("github.com ssh-ed25519 AAAA\n", encoding="utf-8")

    def boom(*a, **k):
        raise requests_error("down")

    requests_error = gitops.requests.ConnectionError
    monkeypatch.setattr(gitops.requests, "get", boom)
    monkeypatch.setattr(gitops.time, "sleep", lambda s: None)
    gitops.Git(str(kh)).pin_github_host_keys()
    assert kh.read_text(encoding="utf-8") == "github.com ssh-ed25519 AAAA\n"

    kh.unlink()
    calls = []

    class Resp:
        def json(self):
            return {"ssh_keys": ["ssh-ed25519 BBBB"]}

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) < 3:
            raise requests_error("down")
        return Resp()

    monkeypatch.setattr(gitops.requests, "get", flaky)
    gitops.Git(str(kh)).pin_github_host_keys()
    assert len(calls) == 3 and kh.read_text(encoding="utf-8") == "github.com ssh-ed25519 BBBB\n"
    assert not (tmp_path / "known_hosts.tmp").exists()

    # The private repos' server (Gitea) is pinned beside GitHub, also when GitHub's list is unavailable
    extra = "[192.0.2.5]:2222 ssh-ed25519 CCCC"
    gitops.Git(str(kh)).pin_github_host_keys([extra])
    assert kh.read_text(encoding="utf-8") == f"github.com ssh-ed25519 BBBB\n{extra}\n"
    monkeypatch.setattr(gitops.requests, "get", boom)
    kh.write_text("github.com ssh-ed25519 AAAA\n", encoding="utf-8")
    gitops.Git(str(kh)).pin_github_host_keys([extra])
    gitops.Git(str(kh)).pin_github_host_keys([extra])
    assert kh.read_text(encoding="utf-8") == f"github.com ssh-ed25519 AAAA\n{extra}\n"


DEPLOY_WORKFLOWS = sorted(p.relative_to(ROOT).as_posix() for p in ROOT.rglob("deploy.yml")
                          if p.parent.name == "workflows" and not {".venv", ".git"} & set(p.parts))


@pytest.mark.parametrize("workflow", DEPLOY_WORKFLOWS)
def test_deploy_workflow_rejects_newlines_in_values(workflow):
    wf = _read(workflow)
    assert "must not contain newlines" in wf
    assert wf.index("must not contain newlines") < wf.index("printf '%s=%s")


def test_agent_deploy_publish_check_allows_udp_and_nothing_else():
    """PUBLISH is host:container pairs, comma-separated; a pair may be /udp (e.g. a syslog listener)."""
    script = _read("deploy/docker-host/agent-deploy")
    check = re.search(r'\[\[ -z "\$PUBLISH" \|\| "\$PUBLISH" =~ (\S+) \]\]', script).group(1)

    def ok(value):
        return subprocess.run([shutil.which("bash") or "bash", "-c", f'[[ "$1" =~ {check} ]]', "_", value]).returncode == 0
    for good in ("8780:8080", "8771:8765,8780:8080", "5514:5514/udp", "8771:8765,8780:8080,5514:5514/udp"):
        assert ok(good), good
    for bad in ("5514:5514/tcp", "5514:5514/UDP", "0.0.0.0:5514:5514/udp", "5514:5514/udp,", "5514/udp",
                "8080:8080 --privileged", "8080:8080;id"):
        assert not ok(bad), bad


def test_agent_deploy_cleanup_keeps_a_successful_exit_code():
    """Root-managed apps deploy without a WORK copy: the EXIT trap must not turn exit 0 into 1
    (set -e treats a false `[[ -n "" ]] && ...` in the trap as a failure)."""
    import shutil
    import subprocess

    import pytest
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    script = _read("deploy/docker-host/agent-deploy")
    cleanup = next(line for line in script.splitlines() if line.startswith("cleanup()"))
    for work in ("", "/nonexistent-agent-deploy-work"):
        prog = f"set -euo pipefail\nWORK='{work}'\n{cleanup}\ntrap cleanup EXIT\nexit 0\n"
        assert subprocess.run([bash, "-c", prog]).returncode == 0, f"WORK={work!r}"
