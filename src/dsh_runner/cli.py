"""Command line: dsh-runner run | sync | check | summary."""
from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import subprocess
import sys

from . import __version__
from .cards import load_cards
from .config import load
from .driver import Driver
from .workers import supervise, worker_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dsh-runner", description=__doc__)
    parser.add_argument("--version", action="version", version=f"dsh-runner {__version__}")
    parser.add_argument("-C", "--repo", type=Path, default=Path.cwd(), help="repository root (default: cwd)")
    parser.add_argument("--config", type=Path, help="config file (default: <repo>/dsh-runner.toml)")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run ready cards until none remain (or one with --once)")
    run.add_argument("--once", action="store_true", help="run at most one card")
    run.add_argument("--card", help="run only this card id")
    run.add_argument("--workers", type=int, help="run this many workers in managed worktrees (default: [runner] workers)")
    run.add_argument("--worker", type=int, help=argparse.SUPPRESS)  # set by the supervisor
    sub.add_parser("sync", help="mirror card files onto the board and exit")
    sub.add_parser("check", help="validate config, cards and tools without running anything")
    summary = sub.add_parser("summary", help="write and print <log_dir>/<id>/SUMMARY.md for a card's sessions")
    summary.add_argument("card", help="card id")
    args = parser.parse_args(argv)

    config = load(args.repo.resolve(), args.config)
    if args.command == "run":
        if args.worker:
            from . import driver as driver_module
            driver_module.LOG_TAG = f"[w{args.worker}] "
            return Driver(worker_config(config, args.worker)).run(once=args.once)
        workers = args.workers or config.workers
        if workers > 1 and not args.card:
            return supervise(config, workers, args.once)
    driver = Driver(config)
    if args.command == "sync":
        tasks = driver.sync_board(load_cards(config.cards_path, config.card_pattern))
        print(f"synced {len(tasks)} board cards")
        return 0
    if args.command == "check":
        return check(driver)
    if args.command == "summary":
        print(driver.write_summary(args.card).read_text())
        return 0
    return driver.run(once=args.once, only=args.card)


def check(driver: Driver) -> int:
    config, problems = driver.config, []
    cards = load_cards(config.cards_path, config.card_pattern)
    print(f"repo     {config.repo} (branch {config.branch})")
    print(f"board    {config.board}, assignee {config.assignee}")
    print(f"cards    {len(cards)} in {config.cards_path}")
    for card in cards.values():
        for dep in card.depends:
            if dep not in cards:
                problems.append(f"{card.id} depends on unknown card {dep}")
        problems += [f"{card.id}: {gap}" for gap in driver.invalid_card(card)]
    dsh = config.dsh_command()
    print(f"dsh      {dsh} (DSH_HOME {config.dsh_home})")
    if not shutil.which(dsh) and not Path(dsh).is_file():
        problems.append("dsh not found: install the DeepSeek Harness CLI or set [dsh] bin")
    else:
        # Launch it the way the runner will: a present file can still fail (e.g. node missing from PATH).
        try:
            launched = subprocess.run([dsh, "--version"], capture_output=True, text=True, timeout=60,
                                      env=driver.dsh_env())
            if launched.returncode:
                reason = (launched.stderr.strip().splitlines() or [f"exit {launched.returncode}"])[0]
                problems.append(f"dsh does not launch: {reason}")
            else:
                print(f"dsh      version {launched.stdout.strip()}")
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"dsh does not launch: {exc}")
    if not shutil.which(driver.board.hermes):
        problems.append("hermes not found: install Hermes Agent or set DSH_RUNNER_HERMES")
    if config.dsh_patch is not None:
        print(f"model    {driver.dsh_setting('model')} (patch {config.dsh_patch})")
    else:
        print(f"model    {driver.dsh_setting('model')} (headless profile default)")
    for slot in config.model_slots():
        print(f"slot     {slot.lock} -> DSH_HOME {slot.home}")
        if not slot.home.is_dir():
            problems.append(f"slot {slot.lock}: DSH home {slot.home} does not exist")
    for problem in problems:
        print(f"problem: {problem}", file=sys.stderr)
    print("ok" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
