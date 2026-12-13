"""Entry point: python -m dockerfile_agent [--once | --render PATH]."""

from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

from . import health
from .agent import Agent
from .config import Config
from .gitops import Git
from .notice import Outbox
from .render import facts, render
from .state import State

log = logging.getLogger("dockerfile_agent")
CYCLE_GRACE = 15 * 60  # longest a cycle (fetching, rendering and pushing every repo) should take


def _health_port() -> int:
    raw = os.environ.get("HEALTH_PORT", "").strip()
    if not raw:
        return 8765
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit(f"HEALTH_PORT must be an integer between 0 and 65535, got {raw!r}") from None
    if not 0 <= port <= 65535:
        raise SystemExit(f"HEALTH_PORT must be between 0 and 65535, got {port}")
    return port


def main() -> None:
    ap = argparse.ArgumentParser(prog="dockerfile_agent")
    ap.add_argument("--once", action="store_true", help="run one cycle and exit")
    ap.add_argument("--render", metavar="PATH", help="print the generated files for a local checkout and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.render:
        tz = os.environ.get("TIMEZONE", "").strip() or Config([]).timezone
        for name, text in render(facts(Path(args.render)), Config([]).base_image, tz).items():
            print(f"==> {name}\n{text}")
        return

    cfg = Config.from_env()
    health_port = _health_port()
    for repo in cfg.repos:
        if not os.path.isfile(cfg.key(repo)):
            log.warning("No deploy key for %s at %s (run deploy/provision.sh)", repo, cfg.key(repo))
    git = Git(os.path.join(os.path.dirname(cfg.state_path), "github_known_hosts"))
    git.pin_github_host_keys([cfg.git_host_key] if cfg.git_host_key else [])
    agent = Agent(cfg, git, State(cfg.state_path), Outbox(cfg.notify_urls))
    log.info("Starting: repos=%s public=%s poll=%ss grace=%smin base=%s tz=%s", ",".join(cfg.repos), cfg.watch_public,
             cfg.poll_seconds, cfg.public_grace_minutes, cfg.base_image, cfg.timezone)
    health.reset()
    health.beat("repo watch", cfg.poll_seconds + CYCLE_GRACE)
    if not args.once and health_port > 0:
        health.serve(port=health_port, name="dockerfile-agent")
    while True:
        health.beat("repo watch", cfg.poll_seconds + CYCLE_GRACE)
        try:
            agent.cycle()
        except Exception:  # keep watching; the next cycle retries
            log.exception("Cycle failed")
        if args.once:
            return
        time.sleep(cfg.poll_seconds)


if __name__ == "__main__":
    main()
