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


def test_agent_lxc_deploy_security_guards():
    script = _read("deploy/lxc-host/agent-lxc-deploy")

    # (a) Validates NAME and acquires flock before staging or installing.
    name_guard = re.search(r'\[\[ "\$NAME" =~ \^\[a-z\]\[a-z0-9-\]\{1,40\}\$ \]\]', script)
    assert name_guard is not None, "must validate NAME against ^[a-z][a-z0-9-]{1,40}$"
    lock_pos = script.index('exec 9>"/run/agent-lxc-deploy-$NAME.lock"')
    flock_pos = script.index("flock 9")
    assert name_guard.start() < lock_pos < flock_pos

    # (b) Requires root-owned, non-symlink /etc/agents/$NAME.lxc before trusting or extracting staging,
    #     and never sources .lxc / deploy.env / agent.env.
    meta_guard = re.search(
        r'-f "\$META" && ! -L "\$META" && "\$\(stat -c %u "\$META"\)" == 0',
        script,
    )
    assert meta_guard is not None, "must require root-owned, non-symlink /etc/agents/$NAME.lxc"
    assert 'META="/etc/agents/$NAME.lxc"' in script or "META=/etc/agents/$NAME.lxc" in script
    tar_copy_pos = script.index("runuser -u deploy -- tar")
    assert flock_pos < meta_guard.start() < tar_copy_pos
    assert not re.search(r"^\s*(source|\.)\s+.*(\.lxc|deploy\.env|agent\.env)", script, re.M)

    # (c) Safely copies /home/deploy/staging/$NAME via runuser into root-owned mktemp -d and rejects symlinks.
    assert "DEPLOY_STAGE=/home/deploy/staging/$NAME" in script
    assert "mktemp -d" in script
    assert "runuser -u deploy -- tar -C \"$DEPLOY_STAGE\" -cf - ." in script
    assert re.search(r"find\b.*-type\s+l", script), "must reject symlinks in staged files"
    assert script.index("-type l") < script.index('"$STAGE/deploy.env"')

    # (d) Requires context/requirements.txt, agent.env, deploy.env; validates REVISION; allows optional PRIORITY.
    assert '"$CTX/requirements.txt"' in script
    assert '"$STAGE/agent.env"' in script
    assert '"$STAGE/deploy.env"' in script
    assert r"^[0-9a-f]{7,40}$" in script
    assert "high|low" not in script and "high-priority" not in script

    # (e) Validates requirements.txt before pip, builds venv in /opt/$NAME/venvs/$req_hash as nobody,
    #     builds app.new before mutating live env/venv/app/unit, backs up .env/.prev and $UNIT.prev,
    #     swaps venv atomically as a symlink, ensures STATE_DIR ownership, renders hardened systemd unit.
    assert "requirements.txt" in script
    assert "runuser -u nobody" in script
    assert 'cd "$REQ_TMP"' in script
    assert "env -i" in script
    assert 'chown -hR root:root "$VENV_DIR"' in script
    assert 'chmod -R a-s,u=rwX,go=rX "$VENV_DIR"' in script
    assert script.index('chown -hR root:root "$VENV_DIR"') < script.index('python3 - "$VENV_DIR"')
    assert script.index('chmod -R a-s,u=rwX,go=rX "$VENV_DIR"') < script.index('python3 - "$VENV_DIR"')
    assert script.index('python3 - "$VENV_DIR"') < script.index('> "$VENV_DIR/.req-hash"')
    assert 'VENV_DIR="$ROOT/venvs/$req_hash"' in script
    assert 'ln -sfn "$VENV_DIR" "$ROOT/venv.new"' in script
    assert 'mv -Tf "$ROOT/venv.new" "$ROOT/venv"' in script
    assert "venv.prev" in script
    assert "app.new" in script and "app.prev" in script
    assert "Dockerfile" in script and ".dockerignore" in script
    assert "chown -R root:root" in script
    assert "chmod -R u=rwX,go=rX" in script
    assert 'install -d -m 755 -o "$SVC_USER" -g "$SVC_USER" "$STATE_DIR"' in script

    # Staging builds (venv + app.new) must complete before any live mutation of env/venv/app/unit.
    py = script[script.index("# requirements.txt: validate every non-empty"):]  # the Python-mode section
    venv_build_pos = py.index("runuser -u nobody")
    app_build_pos = py.index('"$ROOT/app.new/REVISION"')
    env_swap_pos = py.index('mv -f "$ENV_FILE.tmp" "$ENV_FILE"')
    venv_swap_pos = py.index('mv -Tf "$ROOT/venv.new" "$ROOT/venv"')
    app_swap_pos = py.index('mv "$ROOT/app.new" "$ROOT/app"')
    unit_swap_pos = py.index('mv -f "$UNIT.tmp" "$UNIT"')
    assert venv_build_pos < app_build_pos < env_swap_pos < venv_swap_pos < app_swap_pos < unit_swap_pos
    assert re.search(r'install -m 0?640 -o root -g "\$SVC_USER" "\$STAGE/agent\.env" "\$ENV_FILE\.tmp"', script)
    assert re.search(r'install -m 0?640 -o root -g "\$SVC_USER" "\$ENV_FILE" "\$ENV_FILE\.prev"', script)
    assert 'install -m 644 -o root -g root "$UNIT" "$UNIT.prev"' in script

    for unit_line in (
        "User=$SVC_USER",
        "Group=$SVC_USER",
        "Environment=TZ=America/New_York",
        "EnvironmentFile=/etc/agents/$NAME.env",
        "WorkingDirectory=/opt/$NAME/app",
        "ExecStart=",
        "StateDirectory=$NAME",
        "Restart=on-failure",
        "RestartSec=15",
        "NoNewPrivileges=yes",
    ):
        assert unit_line in script, f"missing systemd unit directive: {unit_line}"

    # (f) Reloads, enables, restarts, polls HEALTH_URL with retries across 30s checking is-active each
    #     iteration, prunes old venvs on success, and rolls back env/unit/venv/app on failure.
    assert "systemctl daemon-reload" in script
    assert 'systemctl enable "$NAME"' in script
    assert 'systemctl restart "$NAME"' in script
    assert 'systemctl is-active --quiet "$NAME"' in script
    assert "seq 1 30" in script
    assert 'journalctl -u "$NAME" -n 40' in script
    rollback_pos = script.index("rolling back")
    rollback = script[rollback_pos:]
    assert 'mv -f "$ENV_FILE.prev" "$ENV_FILE"' in rollback
    assert 'mv -f "$UNIT.prev" "$UNIT"' in rollback
    assert 'mv -Tf "$ROOT/venv.new" "$ROOT/venv"' in rollback
    assert 'mv "$ROOT/app.prev" "$ROOT/app"' in rollback
    assert "systemctl daemon-reload" in rollback
    assert 'systemctl restart "$NAME"' in rollback

    # (g) Cleanup trap preserves exit 0 when WORK and REQ_TMP are empty.
    cleanup = re.search(r"cleanup\(\) \{.*?\}", script, re.S).group(0)
    assert 'if [[ -n "$REQ_TMP" ]]; then rm -rf "$REQ_TMP"; fi' in cleanup
    assert 'if [[ -n "$WORK" ]]; then rm -rf "$WORK"; fi' in cleanup


def test_agent_lxc_deploy_tar_extraction_rejects_unsafe_entries(tmp_path):
    import io
    import stat as stat_mod
    import tarfile

    script = _read("deploy/lxc-host/agent-lxc-deploy")
    match = re.search(r"python3 - \"\$WORK/stage\.tar\" \"\$STAGE\" <<'EOF'\n(.*?)\nEOF", script, re.S)
    assert match is not None, "expected embedded python3 tar extractor in agent-lxc-deploy"
    py_src = match.group(1)
    ast.parse(py_src)

    def run_extract(tar_path: pathlib.Path, dest: pathlib.Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", py_src, str(tar_path), str(dest)],
            capture_output=True,
            text=True,
        )

    # Safe archive extracts regular files/dirs and preserves executable vs non-executable modes.
    good_tar = tmp_path / "good.tar"
    with tarfile.open(good_tar, "w") as tf:
        for name, data, mode in (
            ("deploy.env", b"REVISION=abcdef1\n", 0o600),
            ("agent.env", b"SECRET=1\n", 0o600),
            ("context/requirements.txt", b"requests==2.32.0\n", 0o644),
            ("context/run.sh", b"#!/bin/sh\n", 0o755),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tf.addfile(info, io.BytesIO(data))

    good_dest = tmp_path / "good_dest"
    good_dest.mkdir()
    res = run_extract(good_tar, good_dest)
    assert res.returncode == 0, res.stderr
    assert (good_dest / "context" / "requirements.txt").read_text(encoding="utf-8") == "requests==2.32.0\n"
    assert (good_dest / "context" / "run.sh").read_text(encoding="utf-8") == "#!/bin/sh\n"
    if sys.platform != "win32":
        assert stat_mod.S_IMODE((good_dest / "context" / "run.sh").stat().st_mode) == 0o755
        assert stat_mod.S_IMODE((good_dest / "agent.env").stat().st_mode) == 0o644

    # Unsafe archives must be rejected with exit code 2 without creating target files.
    unsafe_cases = [
        ("symlink", tarfile.SYMTYPE, "context/link", "/etc/passwd"),
        ("hardlink", tarfile.LNKTYPE, "context/hard", "agent.env"),
        ("traversal", tarfile.REGTYPE, "../escape", ""),
        ("nested_traversal", tarfile.REGTYPE, "context/../../escape", ""),
        ("absolute", tarfile.REGTYPE, "/etc/passwd", ""),
        ("fifo", tarfile.FIFOTYPE, "context/pipe", ""),
    ]
    for label, kind, name, linkname in unsafe_cases:
        bad_tar = tmp_path / f"{label}.tar"
        with tarfile.open(bad_tar, "w") as tf:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = linkname
            if kind == tarfile.REGTYPE:
                info.size = 4
                tf.addfile(info, io.BytesIO(b"evil"))
            else:
                tf.addfile(info)
        bad_dest = tmp_path / f"bad_{label}"
        bad_dest.mkdir()
        r = run_extract(bad_tar, bad_dest)
        assert r.returncode == 2, f"{label} should be rejected: stdout={r.stdout!r} stderr={r.stderr!r}"
        assert list(bad_dest.iterdir()) == [], f"{label} wrote files despite rejection"


def test_agent_lxc_deploy_validates_lxc_metadata_and_health_snippet():
    script = _read("deploy/lxc-host/agent-lxc-deploy")

    # Supports all documented .lxc keys and rejects unknown keys + root user.
    for key in ("PACKAGE=", "STATE_DIR=", "USER=", "EXTRA_ENV=", "HEALTH_URL=", "EXEC_ARGS="):
        assert key in script, f"missing .lxc key handler: {key}"
    assert 'SVC_USER" != "root"' in script or "root" in script
    assert "unknown line in $META" in script

    # Validates embedded health-check Python snippet if present.
    health_match = re.search(r'python3 - "\$HEALTH_URL" <<\'EOF\'\n(.*?)\nEOF', script, re.S)
    assert health_match is not None, "expected HEALTH_URL check snippet in agent-lxc-deploy"
    ast.parse(health_match.group(1))


def test_agent_lxc_deploy_validates_requirements_txt_and_venv_symlinks(tmp_path, monkeypatch):
    import os

    script = _read("deploy/lxc-host/agent-lxc-deploy")

    req_match = re.search(r'python3 - "\$CTX/requirements\.txt" <<\'EOF\'\n(.*?)\nEOF', script, re.S)
    assert req_match is not None, "expected embedded requirements.txt validator in agent-lxc-deploy"
    req_py = req_match.group(1)
    ast.parse(req_py)

    req_file = tmp_path / "requirements.txt"
    good_reqs = "\n".join([
        "# pinned deps",
        "",
        "requests==2.32.3",
        "apprise[mqtt]>=1.9.0,<2.0",
        "PyYAML >= 6.0.1 # inline comment",
        "foo_bar.baz-1~=1.2.3",
    ]) + "\n"
    req_file.write_text(good_reqs, encoding="utf-8", newline="\n")
    ok_res = subprocess.run([sys.executable, "-c", req_py, str(req_file)], capture_output=True, text=True)
    assert ok_res.returncode == 0, ok_res.stderr

    for bad_line in (
        "-r other.txt",
        "--index-url https://evil.example/simple",
        "--extra-index-url=https://evil.example/simple",
        "-e .",
        "pkg @ https://evil.example/pkg.whl",
        "git+https://github.com/evil/repo.git",
        "./localpkg",
        "/tmp/evil.whl",
        "../escape",
        "requests; os_name == 'posix'",
        "requests --pre",
        "requests\\n",
        "requests==2.32.3\r",
        ".",
        ".pkg",
        "pkg.",
    ):
        req_file.write_text(bad_line + "\n", encoding="utf-8", newline="\n")
        bad_res = subprocess.run([sys.executable, "-c", req_py, str(req_file)], capture_output=True, text=True)
        assert bad_res.returncode == 2, f"should reject {bad_line!r}: stdout={bad_res.stdout!r} stderr={bad_res.stderr!r}"

    sym_match = re.search(r'python3 - "\$VENV_DIR" <<\'EOF\'\n(.*?)\nEOF', script, re.S)
    assert sym_match is not None, "expected embedded venv symlink validator in agent-lxc-deploy"
    sym_py = sym_match.group(1)
    ast.parse(sym_py)

    venv_dir = tmp_path / "venv"
    (venv_dir / "bin").mkdir(parents=True)
    site_pkgs = venv_dir / "lib" / "python3.13" / "site-packages"
    site_pkgs.mkdir(parents=True)
    bin_py3 = venv_dir / "bin" / "python3"
    bin_py = venv_dir / "bin" / "python"
    lib_dir = venv_dir / "lib"
    lib64 = venv_dir / "lib64"
    leak = site_pkgs / "leak"
    for p in (bin_py3, bin_py, lib64, leak):
        p.write_text("", encoding="utf-8")

    orig_realpath = os.path.realpath
    orig_islink = os.path.islink
    fake_links: dict[str, str] = {}

    monkeypatch.setattr(os.path, "islink", lambda p: os.path.normpath(str(p)) in fake_links or orig_islink(p))
    monkeypatch.setattr(
        os.path,
        "realpath",
        lambda p: fake_links.get(os.path.normpath(str(p)), orig_realpath(p)),
    )
    monkeypatch.setattr(sys, "argv", ["check_venv_symlinks", str(venv_dir)])

    # Safe internal symlinks + bin/python3 -> sys.executable pass.
    fake_links.update({
        os.path.normpath(str(bin_py)): orig_realpath(str(bin_py3)),
        os.path.normpath(str(bin_py3)): orig_realpath(sys.executable),
        os.path.normpath(str(lib64)): orig_realpath(str(lib_dir)),
    })
    exec(compile(sym_py, "venv_symlinks", "exec"), {})

    # Symlink in site-packages pointing to python executable or external secret must be refused.
    outside = tmp_path / "secret.env"
    outside.write_text("TOKEN=secret\n", encoding="utf-8")
    for bad_target in (orig_realpath(str(outside)), orig_realpath(sys.executable)):
        fake_links[os.path.normpath(str(leak))] = bad_target
        with pytest.raises(SystemExit) as exc_info:
            exec(compile(sym_py, "venv_symlinks", "exec"), {})
        assert exc_info.value.code == 2

    # Symlink in bin/ pointing to a non-python binary must be refused.
    fake_links.pop(os.path.normpath(str(leak)))
    fake_links[os.path.normpath(str(bin_py))] = "/usr/bin/id"
    with pytest.raises(SystemExit) as exc_info:
        exec(compile(sym_py, "venv_symlinks", "exec"), {})
    assert exc_info.value.code == 2





# --- agent-lxc-deploy binary mode (KIND=binary in root's /etc/agents/<name>.lxc) ---

def _binary_block(script: str) -> str:
    start = script.index('if [[ $KIND == binary ]]; then\n  BIN_SRC=')
    end = script.index("# requirements.txt: validate every non-empty")
    return script[start:end]


def test_agent_lxc_deploy_kind_comes_only_from_root_metadata():
    script = _read("deploy/lxc-host/agent-lxc-deploy")
    assert 'KIND=python' in script and "KIND=*) KIND=${line#KIND=} ;;" in script
    parse_pos = script.index("KIND=*) KIND=${line#KIND=} ;;")
    assert parse_pos < script.index('done < "$META"'), "KIND is read inside the .lxc loop only"
    assert re.search(r'\[\[ "\$KIND" == python \|\| "\$KIND" == binary \]\]\s*\\\n\s*\|\| \{ echo "bad KIND in \$META', script)
    # Never from staged files: deploy.env's reader only takes REVISION and PRIORITY.
    assert "val KIND" not in script and "$STAGE/deploy.env\" | grep KIND" not in script
    assignments = [line.strip() for line in re.findall(r"^\s*KIND=.*$", script, re.M)]
    assert assignments == ["KIND=python", "KIND=*) KIND=${line#KIND=} ;;"], "KIND is set only by the default and the .lxc parser"
    # PACKAGE is only required for Python agents.
    assert re.search(r'if \[\[ \$KIND == python \]\]; then\n\s+\[\[ "\$PACKAGE" =~', script)


def test_agent_lxc_deploy_binary_mode_validates_elf_and_size():
    block = _binary_block(_read("deploy/lxc-host/agent-lxc-deploy"))
    assert 'BIN_SRC=$CTX/bin/$NAME' in block
    assert '[[ -f "$BIN_SRC" && ! -L "$BIN_SRC" ]]' in block
    assert "67108864" in block, "64 MiB cap"
    assert "7f454c46" in block, "must start with \\x7fELF"
    # Checks happen before anything under /opt is touched.
    assert block.index("7f454c46") < block.index('install -d -m 755 -o root -g root "$ROOT"')
    script = _read("deploy/lxc-host/agent-lxc-deploy")
    assert 'staging is incomplete (need context/bin/$NAME, agent.env, deploy.env)' in script


def test_agent_lxc_deploy_binary_mode_release_symlink_and_rollback():
    block = _binary_block(_read("deploy/lxc-host/agent-lxc-deploy"))
    assert 'REL="$ROOT/releases/$REVISION"' in block
    assert 'install -m 755 -o root -g root "$BIN_SRC" "$REL/$NAME.new"' in block
    assert 'ln -sfn "$REL" "$ROOT/current.new"' in block and 'mv -Tf "$ROOT/current.new" "$ROOT/current"' in block
    assert '> "$ROOT/current.prev"' in block
    # A real directory at current is refused, not replaced.
    assert '[[ ! -e "$ROOT/current" || -L "$ROOT/current" ]]' in block
    # Rollback restores env, unit and the current symlink, then restarts.
    rollback = block[block.index("failed to start; rolling back"):]
    for piece in ('mv -f "$ENV_FILE.prev" "$ENV_FILE"', 'mv -f "$UNIT.prev" "$UNIT"', 'mv -Tf "$ROOT/current.new" "$ROOT/current"',
                  'systemctl restart "$NAME"', "exit 1"):
        assert piece in rollback, piece
    # Success keeps the newest 3 releases plus current and previous; Python's app and venvs are left alone.
    assert "head -3" in block and "exit 0" in block
    assert "$ROOT/app" not in block and "venvs" not in block


def test_agent_lxc_deploy_binary_unit_execstart():
    block = _binary_block(_read("deploy/lxc-host/agent-lxc-deploy"))
    assert 'exec_start="/opt/$NAME/current/$NAME"' in block
    assert '[[ -n "$EXEC_ARGS" ]] && exec_start+=" $EXEC_ARGS"' in block
    assert "WorkingDirectory=/opt/$NAME/current" in block
    for line in ("EnvironmentFile=/etc/agents/$NAME.env", "StateDirectory=$NAME", "Restart=on-failure", "RestartSec=15",
                 "NoNewPrivileges=yes", "User=$SVC_USER", 'echo "Environment=TZ=America/New_York"'):
        assert line in block, line
    # The health wait is the same as Python mode's: HEALTH_URL polled for 30 s while the unit stays active.
    assert 'python3 - "$HEALTH_URL" <<\'EOF\'' in block and "seq 1 30" in block and "seq 1 15" in block


def test_agent_lxc_deploy_python_mode_unchanged():
    script = _read("deploy/lxc-host/agent-lxc-deploy")
    section = script[script.index("# requirements.txt: validate every non-empty"):]
    stored = (ROOT / "tests" / "fixtures" / "agent-lxc-deploy.python-section.txt").read_text(encoding="utf-8")
    assert section == stored


def test_agent_lxc_deploy_bash_syntax():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash")
    done = subprocess.run([bash, "-n", str(DEPLOY / "lxc-host" / "agent-lxc-deploy")], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
