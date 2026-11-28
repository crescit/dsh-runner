"""Card driver: runs kanban cards through DSH headless and verifies the result.

Each runner works one card at a time in its own checkout; several runners (clones or worktrees on their own branches)
can share a board and a pool of model slots. Per card:
  1. merge new planner commits (optional planner branch) and run the setup command;
  2. mirror card files onto the Hermes kanban board (idempotent);
  3. take a free model slot, then claim the first non-gate card whose dependencies have landed here;
  4. run DSH headless; the worker edits files but never commits;
  5. verify: only `allowed` files changed and the acceptance command passes when the driver re-runs it;
  6. commit on the worker's behalf and complete the card, or retry, then block it and move on.
"""
from __future__ import annotations

from contextlib import contextmanager
import dataclasses
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

from .board import Board
from .cards import Card, load_cards
from .config import Config, Slot

HEADER = """RUNNER NOTE (read first)
- You are the worker model running in the DSH headless harness. There are NO kanban tools: ignore any mention of kanban.
- Repository: {repo}. Work only inside it.
- Edit ONLY these files: {allowed}. Any other change makes the card fail.
- Do NOT run git add/commit/checkout/stash. The runner reviews and commits your work.
{rules}- WORKFLOW: inspect the named APIs, then write the implementation and run the acceptance command.
  Create or edit test files ONLY if they appear in the allowed list; a test file outside it fails the card.
  Existing contract tests are read-only. Make incremental edits; do not wait for a complete design.
- Never end your turn after only reading or planning: the same turn must write the file and run the tests.
- Acceptance command: `{accept}`. Iterate until it passes, then stop.
- If you are stuck on the same error twice, stop and explain the exact error in your final message.
- Final message: a short report of what you changed and the last acceptance output line.
{retry}
"""
NUDGE = ("Continue the unfinished implementation from the current files and session context. Write or fix code in "
         "{allowed} with the file tools in this turn, then run `{accept}` and fix failures until it passes.")
TRUNCATED_NUDGE = ("Your last turn hit the output-token limit before the work was written. Do not read more files: you "
                   "already have the context. Keep reasoning short, write {allowed} now with the file tools, then run "
                   "`{accept}` and fix failures until it passes.")


class Stopped(Exception):
    """STOP or PAUSE was requested while a card was running."""


class Unreachable(Exception):
    """DSH produced no output after every infrastructure retry."""


class BrokenSetup(Exception):
    """DSH could not be launched at all (exit 126/127): a local setup problem, never worth retrying."""


def launch_failure(stats: dict, logdir: Path, tag: str = "") -> str | None:
    """The stderr line explaining a failed launch (missing interpreter, not executable), or None."""
    if stats["exit"] not in (126, 127) or stats["tool_calls"] or stats["output_tokens"]:
        return None
    stderr = (logdir / f"stderr{tag}.txt").read_text(errors="replace").strip().splitlines()
    return stderr[0] if stderr else f"exit {stats['exit']}"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


LOG_TAG = ""  # "[w2] " in a managed worker, so interleaved output stays readable


def log(message: str) -> None:
    print(f"{now()} {LOG_TAG}{message}", flush=True)


class Driver:
    def __init__(self, config: Config, board: Board | None = None):
        self.base = config
        self.config = config
        self.board = board or Board(config.board)
        self.held: set[str] = set()
        # Cards this process already ran. One that comes up again means the board never recorded the outcome
        # (Hermes refused the update); running it again would loop forever, so it is skipped until the next run.
        self.attempted: set[str] = set()
        self.last_session_end = 0.0
        self.interrupted = False  # SIGINT/SIGTERM: stop like the STOP file, parking work and releasing the card

    # --- git and working tree ---------------------------------------------------------------------------------

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(["git", "-C", str(self.config.repo), *args], capture_output=True, text=True)
        if check and result.returncode:
            raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip()}")
        return result.stdout.strip()

    def snapshot(self) -> dict[str, str]:
        """Content hash of every tracked or untracked, non-ignored file."""
        snap = {}
        for name in self.git("ls-files", "-co", "--exclude-standard").splitlines():
            path = self.config.repo / name
            if path.is_file() and not name.startswith(self.config.always_ignored) and not is_bytecode(name):
                snap[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return snap

    @staticmethod
    def changed(before: dict, after: dict) -> list[str]:
        return sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f))

    def revert(self, paths) -> None:
        tracked = set(self.git("ls-files").splitlines())
        for name in paths:
            if name in tracked:
                self.git("checkout", "--", name)
            else:
                (self.config.repo / name).unlink(missing_ok=True)

    def dirty(self) -> list[str]:
        lines = self.git("status", "--porcelain").splitlines()
        return [line for line in lines
                if line[3:] and not line[3:].startswith(self.config.always_ignored) and not is_bytecode(line[3:])]

    # --- board ------------------------------------------------------------------------------------------------

    def done_ids(self, tasks: dict, cards: dict[str, Card]) -> set[str]:
        """Done on the board, or a commit whose subject is exactly "<id>: <title>" exists on the branch."""
        done = {cid for cid, task in tasks.items() if task.get("status") in ("done", "archived")}
        subjects = {f"{cid}: {card.title}": cid for cid, card in cards.items()}
        for line in self.git("log", "--format=%s", self.config.branch, check=False).splitlines():
            if line.strip() in subjects:
                done.add(subjects[line.strip()])
        return done

    def landed_ids(self, cards: dict[str, Card]) -> set[str]:
        """Cards whose commit is on this checkout's branch, so later cards can build on the code."""
        subjects = {f"{cid}: {card.title}": cid for cid, card in cards.items()}
        return {subjects[line.strip()] for line in self.git("log", "--format=%s", "HEAD", check=False).splitlines()
                if line.strip() in subjects}

    @staticmethod
    def unmerged(card: Card, done: set[str], landed: set[str], tasks: dict) -> list[str]:
        """Dependencies that are done but whose runner commit has not reached this branch yet.

        A dependency completed by hand (no `commit <sha>` result) counts as soon as the board says it is done.
        """
        return [d for d in card.depends if d in done and d not in landed
                and str(tasks.get(d, {}).get("result") or "").startswith("commit ")]

    def sync_board(self, cards: dict[str, Card]) -> dict:
        """Mirror the card files: create missing tasks, set dependency links exactly, promote ready ones."""
        tasks = self.board.tasks()
        for cid, card in cards.items():
            if cid not in tasks:
                self.board.create(card, self.config.assignee, self.config.repo)
        tasks = self.board.tasks()
        done = self.done_ids(tasks, cards)
        for cid, card in cards.items():
            if cid not in tasks:
                continue
            tid = tasks[cid]["id"]
            shown = self.board.show(tid)
            if shown and cid not in done:
                body = (shown.get("task") or {}).get("body", card.body)
                if tasks[cid].get("title") != card.task_title or body != card.body:
                    self.board.edit(tid, card.task_title, card.body)
            current = set(shown.get("parents", []))
            wanted = {tasks[d]["id"] for d in card.depends if d in tasks}
            for parent in sorted(wanted - current):
                self.board.link(parent, tid)
            for parent in sorted(current - wanted):
                self.board.unlink(parent, tid)
        self.complete_landed(cards, tasks, done)
        tasks = self.board.tasks()
        for cid, card in cards.items():
            if cid in tasks and cid not in done and tasks[cid].get("status") == "todo" \
                    and all(d in done for d in card.depends):
                self.board.promote(tasks[cid]["id"])
        return self.board.tasks()

    @staticmethod
    def dependency_order(cards: dict[str, Card]) -> list[str]:
        """Card ids with every dependency before its dependents (unknown or cyclic links are ignored)."""
        order, seen = [], set()

        def visit(cid: str, path: frozenset) -> None:
            if cid in seen or cid in path or cid not in cards:
                return
            for dep in cards[cid].depends:
                visit(dep, path | {cid})
            seen.add(cid)
            order.append(cid)

        for cid in sorted(cards):
            visit(cid, frozenset())
        return order

    def complete_landed(self, cards: dict[str, Card], tasks: dict, done: set[str]) -> None:
        """Mark done every task whose card is done by commit but whose board status is not.

        A card landed by hand, or committed while its task sat in todo, otherwise stays open on the board, and Hermes
        refuses to promote, claim or complete its dependents (unsatisfied parents). Parents go first for that reason.
        A running task is left alone: a live runner owns it and completes it itself.
        """
        branch = self.config.land_to or self.config.branch
        for cid in self.dependency_order(cards):
            task = tasks.get(cid)
            if cid not in done or task is None or task.get("status") in ("done", "archived", "running"):
                continue
            if self.board.complete(task["id"], f"commit on {branch}", "landed: its commit is on the branch"):
                log(f"{cid}: marked done on the board (commit on {branch})")
            else:
                log(f"{cid}: board refused completion: {self.board.last_error}")

    # --- pacing and stop controls -----------------------------------------------------------------------------

    def stop_requested(self) -> bool:
        return self.interrupted or self.config.stop_file.exists() or self.config.pause_file.exists()

    def cooldown(self) -> int:
        """<log_dir>/COOLDOWN_S (an integer, at least 60) overrides the configured cooldown while running."""
        try:
            return max(60, int((self.config.log_path / "COOLDOWN_S").read_text().strip()))
        except (OSError, ValueError):
            return self.config.cooldown_s

    def cool_down(self) -> bool:
        if self.last_session_end + self.cooldown() > time.time():
            log(f"cooling down {int(self.last_session_end + self.cooldown() - time.time())}s before the next session")
        while time.time() < self.last_session_end + self.cooldown():
            if self.stop_requested():
                return False
            time.sleep(min(3, self.config.poll_s))
        return True

    @contextmanager
    def model_slot(self):
        """Take the first free model slot (non-blocking flock on its lock file) and point DSH at its home.

        Runners sharing lock files take turns per model server instead of overloading it. Yields the slot, or None
        when PAUSE appears while every slot is busy, so the caller goes back to waiting out the pause.
        """
        slots = self.base.model_slots()
        handles = []
        try:
            for slot in slots:
                slot.lock.parent.mkdir(parents=True, exist_ok=True)
                handles.append(slot.lock.open("a"))
            announced = False
            while True:
                for slot, handle in zip(slots, handles):
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    self.config = dataclasses.replace(self.base, dsh_home=slot.home)
                    try:
                        yield slot
                    finally:
                        self.config = self.base
                        fcntl.flock(handle, fcntl.LOCK_UN)
                    return
                if not announced:
                    log(f"all {len(slots)} model slot(s) busy ({', '.join(str(s.lock) for s in slots)}); waiting")
                    announced = True
                if self.interrupted or self.config.stop_file.exists():
                    raise Stopped
                if self.config.pause_file.exists():
                    yield None
                    return
                time.sleep(min(30, self.config.poll_s * 10))
        finally:
            for handle in handles:
                handle.close()

    def card_lock(self, cid: str):
        """An open, flock-held file while this runner owns the card; None when another runner on this host does.

        The kernel drops the lock when its process dies, so a held lock always means a live owner.
        """
        self.config.claims_path.mkdir(parents=True, exist_ok=True)
        handle = (self.config.claims_path / f"{cid}.lock").open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            handle.close()
            return None

    def claim_ttl(self) -> int:
        run_s = self.config.run_timeout_min * 60
        return (self.config.attempts * (run_s + self.config.accept_timeout_min * 60) +
                self.config.infra_backoff_s * 2 ** self.config.infra_retries)

    # --- DSH sessions -----------------------------------------------------------------------------------------

    def dsh_env(self) -> dict[str, str]:
        env = self.config.worker_env()
        dotenv = self.config.dsh_home / ".env"
        if dotenv.is_file():
            for line in dotenv.read_text().splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, value = line.split("=", 1)
                    env[key.strip()] = shlex.split(value)[0] if value.strip() else ""
        return env

    @staticmethod
    def patch_setting(text: str, name: str):
        """The `agent-default-model` entry in a patch file (repo or profile), with any indentation."""
        # Lines up to the next list entry (`- id: ...`) only, so another entry's keys never match.
        return re.search(rf"id: agent-default-model\n(?:(?![ \t]*- ).*\n)*?[ \t]*{name}: (\S+)", text)

    def dsh_setting(self, name: str) -> str:
        """The default model or reasoning effort: the repository patch first, then the headless profile."""
        if self.config.dsh_patch is not None:
            try:
                patch_text = self.config.dsh_patch.read_text()
            except OSError:
                patch_text = ""
            match = self.patch_setting(patch_text, name)
            if match:
                return match.group(1)
        patch = self.config.dsh_home / "profiles" / "headless" / "cordis.patch.yml"
        text = patch.read_text() if patch.is_file() else ""
        match = self.patch_setting(text, name)
        return match.group(1) if match else "default"

    @staticmethod
    def read_events(path: Path) -> list[dict]:
        events = []
        if path.exists():
            for line in path.read_text(errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    events.append(event)
        return events

    def run_dsh(self, prompt: str, logdir: Path, session_id: str | None = None, tag: str = "",
                budget: float | None = None) -> dict:
        budget = self.config.run_timeout_min * 60 if budget is None else min(self.config.run_timeout_min * 60, budget)
        (logdir / f"prompt{tag}.txt").write_text(prompt)
        events_path = logdir / f"events{tag}.ndjson"
        if self.stop_requested() or not self.cool_down():
            events_path.write_text("")
            return dict(exit="stopped", minutes=0.0, seconds=0.0, tool_calls=0, output_tokens=0, final="",
                        session=session_id)
        start = time.monotonic()
        if self.config.dsh_patch is not None:
            command = [self.config.dsh_command(), "--profile", "headless", "--patch", str(self.config.dsh_patch),
                       "--json", *(["--session-id", session_id] if session_id else []), "-"]
        else:
            command = [self.config.dsh_command(), "headless", "--json",
                       *(["--session-id", session_id] if session_id else []), "-"]
        with events_path.open("wb") as out, (logdir / f"stderr{tag}.txt").open("wb") as err:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err, cwd=self.config.repo,
                                       env=self.dsh_env(), start_new_session=True)
            process.stdin.write(prompt.encode())
            process.stdin.close()
            try:
                while (code := process.poll()) is None:
                    if self.stop_requested():
                        kill_group(process)
                        code = "stopped"
                        break
                    if time.monotonic() - start >= budget:
                        kill_group(process)
                        code = "timeout"
                        break
                    time.sleep(self.config.poll_s)
            finally:
                self.last_session_end = time.time()
        events = self.read_events(events_path)
        seconds = time.monotonic() - start
        stats = dict(
            exit=code, minutes=round(seconds / 60, 1), seconds=seconds,
            tool_calls=sum(e.get("type") == "tool_call" for e in events),
            output_tokens=sum(e.get("usage", {}).get("outputTokens", 0) for e in events if e.get("phase") == "step_end"),
            final=next((e.get("text", "") for e in reversed(events) if e.get("type") == "final"), ""),
            session=next((e.get("sessionId") for e in events if e.get("type") == "session"), session_id),
            truncated=any(e.get("phase") == "turn_end" and (e.get("reason") or {}).get("kind") == "max-tokens"
                          for e in events),
        )
        (logdir / f"supervision{tag}.json").write_text(json.dumps(stats, indent=2))
        return stats

    @staticmethod
    def infra_failure(stats: dict) -> bool:
        """DSH exited with an error before the model produced anything (server down, network, credentials)."""
        return stats["exit"] not in (0, "timeout", "stopped") and not stats["tool_calls"] and not stats["output_tokens"]

    def run_dsh_retrying(self, prompt: str, logdir: Path, tid: str, session_id: str | None) -> dict:
        """Retry with backoff when DSH fails without output; such runs do not consume a card attempt."""
        for k in range(1, self.config.infra_retries + 1):
            stats = self.run_dsh(prompt, logdir, session_id=session_id)
            if (reason := launch_failure(stats, logdir)) is not None:
                raise BrokenSetup(f"could not launch {self.config.dsh_command()}: {reason}")
            if not self.infra_failure(stats):
                return stats
            logdir.rename(logdir.with_name(f"{logdir.name}-infra{k}-{datetime.now():%H%M%S%f}"))
            logdir.mkdir()
            wait = self.config.infra_backoff_s * 2 ** (k - 1)
            log(f"infra failure (exit {stats['exit']}, no output); retry {k}/{self.config.infra_retries} in {wait}s")
            self.board.comment(tid, f"runner: DSH failed with no output (exit {stats['exit']}); infra retry "
                                           f"{k}/{self.config.infra_retries} in {wait}s, not counted as an attempt")
            deadline = time.time() + wait
            while time.time() < deadline:
                if self.stop_requested():
                    return {**stats, "exit": "stopped"}
                time.sleep(min(10, self.config.poll_s))
        return self.run_dsh(prompt, logdir, session_id=session_id)

    # --- acceptance and carried work --------------------------------------------------------------------------

    def acceptance(self, command: str, logdir: Path) -> tuple[bool, list[str]]:
        try:
            result = subprocess.run(command, shell=True, cwd=self.config.repo, capture_output=True, text=True,
                                    timeout=self.config.accept_timeout_min * 60, env=self.config.worker_env())
            output, ok = result.stdout + result.stderr, result.returncode == 0
        except subprocess.TimeoutExpired:
            output, ok = "acceptance TIMED OUT", False
        (logdir / "accept.log").write_text(output)
        return ok, output.strip().splitlines()[-25:]

    def invalid_card(self, card: Card) -> list[str]:
        """Files the acceptance command names must exist already or be among the card's allowed outputs."""
        gaps = []
        for token in shlex.split(card.accept):
            if "/" in token and re.fullmatch(r"[\w./-]+\.\w+", token) and not token.startswith(("/", "-")):
                if not (self.config.repo / token).is_file() and token not in card.allowed:
                    gaps.append(f"missing acceptance input outside allowed files: {token}")
        return gaps

    def evidence(self, logdir: Path, allowed: list[str]) -> str:
        """Concrete discoveries from earlier sessions (tool requests, file state); see handoff() for the digest."""
        calls = []
        for path in sorted(logdir.glob("events*.ndjson")):
            for event in self.read_events(path):
                if event.get("type") == "tool_call":
                    args = event.get("input", {})
                    detail = args.get("file_path", args.get("command", args.get("pattern", "")))
                    calls.append(f"{event.get('tool')}: {str(detail)[:200]}")
        progress = {f: hashlib.sha256((self.config.repo / f).read_bytes()).hexdigest()
                    for f in allowed if (self.config.repo / f).is_file()}
        return ("Current allowed files: " + json.dumps(progress) +
                "\nRecent completed investigation/tool requests (reuse their results in this session):\n" +
                "\n".join(calls[-16:]))

    def handoff(self, logdirs: list[Path], limit: int | None = None) -> str:
        """Digest of earlier sessions for a fresh retry, in two parts within `handoff_chars`: every note the model wrote
        (abbreviated, so early findings survive) and the most recent tool requests with the start of their results."""
        notes, steps = [], []
        for logdir in logdirs:
            for path in sorted(logdir.glob("events*.ndjson"), key=lambda p: p.stat().st_mtime):
                calls = {}
                for event in self.read_events(path):
                    kind = event.get("type")
                    if kind == "thinking" and event.get("text"):
                        notes.append("- " + " ".join(event["text"].split())[:220])
                    elif kind == "final" and event.get("text"):
                        notes.append("- final message: " + " ".join(event["text"].split())[:600])
                    elif kind == "tool_call":
                        args = event.get("input", {})
                        detail = args.get("file_path", args.get("command", args.get("pattern", "")))
                        calls[event.get("callId")] = f"{event.get('tool')}: " + " ".join(str(detail).split())[:200]
                    elif kind == "tool_result" and event.get("callId") in calls:
                        result = " ".join(str(event.get("result", "")).split())[:300]
                        steps.append(calls.pop(event["callId"]) + "\n  -> " + result)

        def tail(lines: list[str], limit: int) -> str:
            kept, size = [], 0
            for line in reversed(lines):
                if size + len(line) + 1 > limit:
                    kept.append("[earlier entries trimmed]")
                    break
                kept.append(line)
                size += len(line) + 1
            return "\n".join(reversed(kept))

        if not notes and not steps:
            return ""
        limit = limit or self.config.handoff_chars
        note_text = tail(notes, limit // 2)
        step_text = tail(steps, limit - len(note_text))
        return "Its notes, in order:\n" + note_text + "\nIts most recent tool requests and results:\n" + step_text

    def session_dirs(self, cid: str) -> list[Path]:
        """Every session log of a card, oldest first: archived runs (prev-<time>-attempt-N), then the current one."""
        base = self.config.log_path / cid
        return sorted(base.glob("prev-*-attempt-*")) + sorted(p for p in base.glob("attempt-*") if p.is_dir())

    def write_summary(self, cid: str) -> Path:
        """Write <log_dir>/<id>/SUMMARY.md: each session's outcome and a digest of what it did, for people to read."""
        dirs = self.session_dirs(cid)
        lines = [f"# {cid}: what the sessions did", "", f"Updated {now()}.", "", "## Sessions", ""]
        for d in dirs:
            stats = {}
            for name in ("result.json", "supervision.json"):
                if (d / name).is_file():
                    try:
                        stats = json.loads((d / name).read_text())
                        break
                    except ValueError:
                        pass
            started = (datetime.fromtimestamp((d / "prompt.txt").stat().st_mtime, timezone.utc).isoformat(
                timespec="seconds") if (d / "prompt.txt").is_file() else "?")
            lines.append(f"- {d.name}: started {started}, exit {stats.get('exit', '?')}, "
                         f"{stats.get('minutes', '?')} min, {stats.get('tool_calls', '?')} tool calls, "
                         f"acceptance {stats.get('acceptance', 'not run')}")
            if stats.get("accept_tail"):
                lines.append("  acceptance tail: " + " | ".join(stats["accept_tail"]))
        lines += ["", "## Digest (notes and tool results, oldest first)", "",
                  self.handoff(dirs, limit=self.config.summary_chars) or "(no session events)", ""]
        path = self.config.log_path / cid / "SUMMARY.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines))
        return path

    def archive_attempts(self, card: Card) -> list[Path]:
        """Move attempt logs left by an earlier run of this card aside (new attempts reuse the names); return them."""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        moved = []
        for old in sorted((self.config.log_path / card.id).glob("attempt-*")):
            if old.is_dir() and any(old.iterdir()):
                dest = old.with_name(f"prev-{stamp}-{old.name}")
                old.rename(dest)
                moved.append(dest)
        return moved

    def carry_dir(self, cid: str) -> Path:
        return self.config.log_path / cid / "carry"

    def save_carry(self, card: Card, base: dict, stats: dict, logdir: Path, model: str) -> None:
        """Keep unfinished in-scope edits and run notes so a later run resumes instead of restarting."""
        carry = self.carry_dir(card.id)
        notes_path = carry / "notes.json"
        notes = json.loads(notes_path.read_text()) if notes_path.is_file() else {"runs": []}
        files = [f for f in self.changed(base, self.snapshot()) if f in card.allowed]
        if files:
            shutil.rmtree(carry / "files", ignore_errors=True)
            for name in files:
                if (self.config.repo / name).is_file():
                    dest = carry / "files" / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes((self.config.repo / name).read_bytes())
            notes["files"] = {f: {"base": base.get(f), "deleted": not (self.config.repo / f).is_file()} for f in files}
        notes["runs"] = (notes["runs"] + [dict(
            at=now(), model=model, attempt=stats.get("attempt"), exit=stats.get("exit"), minutes=stats.get("minutes"),
            acceptance=stats.get("acceptance"), accept_tail=stats.get("accept_tail", []),
            final=(stats.get("final") or "")[-1500:],
            investigated=self.handoff([logdir]))])[-4:]
        carry.mkdir(parents=True, exist_ok=True)
        notes_path.write_text(json.dumps(notes, indent=2))

    def restore_carry(self, card: Card) -> str:
        """Restore carried files whose committed content is unchanged since they were saved; return a prompt note."""
        notes_path = self.carry_dir(card.id) / "notes.json"
        if not notes_path.is_file():
            return ""
        notes = json.loads(notes_path.read_text())
        current = self.snapshot()
        restored, stale = [], []
        for name, meta in notes.get("files", {}).items():
            if current.get(name) != meta["base"]:
                stale.append(name)
                continue
            if meta["deleted"]:
                (self.config.repo / name).unlink(missing_ok=True)
            else:
                (self.config.repo / name).parent.mkdir(parents=True, exist_ok=True)
                (self.config.repo / name).write_bytes((self.carry_dir(card.id) / "files" / name).read_bytes())
            restored.append(name)
        lines = ["\nPRIOR WORK ON THIS CARD (earlier runs, possibly by another model). Continue it; do not start over."]
        if restored:
            lines.append(f"Restored their unfinished edits into the working tree: {restored}")
        if stale:
            lines.append(f"Not restored because the committed file changed since: {stale}")
        for run in notes["runs"]:
            lines.append(f"- {run['at']} {run['model']} attempt {run['attempt']}: exit {run['exit']}, "
                         f"{run['minutes']} min, acceptance {run['acceptance']}")
            if run["accept_tail"]:
                lines.append("  acceptance tail: " + " | ".join(run["accept_tail"]))
            if run["final"]:
                lines.append("  its final message: " + run["final"].replace("\n", " ")[:800])
        if notes["runs"] and notes["runs"][-1]["investigated"]:
            lines.append("Digest of the last run (its notes and tool results; build on them, do not redo them):\n" +
                         notes["runs"][-1]["investigated"])
        return "\n".join(lines) + "\n"

    # --- one card ---------------------------------------------------------------------------------------------

    def prompt(self, card: Card, retry: str) -> str:
        rules = "".join(f"- {rule}\n" for rule in self.config.worker_rules)
        return HEADER.format(repo=self.config.repo, allowed=", ".join(card.allowed), accept=card.accept,
                             rules=rules, retry=retry) + "\n" + card.body

    def run_card(self, card: Card, task: dict) -> bool:
        gaps = self.invalid_card(card)
        if gaps:
            raise ValueError("Invalid card: " + "; ".join(gaps))
        tid, allowed, accept = task["id"], card.allowed, card.accept
        run_s = self.config.run_timeout_min * 60
        model, effort = self.dsh_setting("model"), self.dsh_setting("reasoningEffort")
        self.board.comment(tid, f"runner: start {card.id} at {self.git('rev-parse', '--short', 'HEAD')} "
                                       f"(DSH {model}, effort {effort})")
        retry, continuation = "", None
        card_start = self.snapshot()
        # A card can already be complete when earlier work or a prior card satisfied its
        # acceptance contract. Verify that before starting a model session: asking the
        # model to make an unnecessary edit causes needless nudges and cooldowns.
        preflight_dir = self.config.log_path / card.id / "preflight"
        preflight_dir.mkdir(parents=True, exist_ok=True)
        already_ok, preflight_tail = self.acceptance(accept, preflight_dir)
        preflight_changes = self.changed(card_start, self.snapshot())
        if already_ok and not preflight_changes:
            summary = {"acceptance": "PASS", "touched": [], "verification": "no-change"}
            (preflight_dir / "result.json").write_text(json.dumps({
                "attempt": 0, "model": model, "effort": effort, "minutes": 0.0,
                "tool_calls": 0, "output_tokens": 0, "acceptance": "PASS", "touched": [],
                "verification": "no-change", "accept_tail": preflight_tail, "at": now(),
            }, indent=2))
            if not self.board.complete(tid, "verified no-change", f"{card.id} already satisfies acceptance; " +
                                       json.dumps(summary)):
                problem = self.board.last_error
                log(f"{card.id}: already satisfies acceptance, but the board refused completion: {problem}")
                self.board.comment(tid, f"runner: {card.id} already passes acceptance with no changes, but the "
                                        f"board refused to complete it ({problem}). Complete it by hand.")
                return False
            return True
        if preflight_changes:
            # Acceptance commands may generate files. They cannot count as evidence that
            # the card was already complete, so restore the checkout before the model run.
            self.revert(preflight_changes)
        prior = self.restore_carry(card)
        self.archive_attempts(card)
        earlier = sorted((self.config.log_path / card.id).glob("prev-*-attempt-*"))
        digest = self.handoff(earlier) if earlier else ""
        if digest:
            # The archived logs are the full record of earlier sessions (a carry saved by an older runner may hold
            # only a list of commands), so their digest replaces the carry's.
            prior = prior.split("Digest of the last run")[0] + (
                "Digest of earlier sessions on this card (their notes and tool results; build on them, do not redo "
                "them):\n" + digest + "\n")
        for attempt in range(1, self.config.attempts + 1):
            logdir = self.config.log_path / card.id / f"attempt-{attempt}"
            logdir.mkdir(parents=True, exist_ok=True)
            before = self.snapshot()
            prompt = self.prompt(card, retry) + ("\n" + prior if attempt == 1 and prior else "")
            attempt_start = time.monotonic()
            if attempt == 1 and prior and any(f in allowed for f in self.changed(card_start, self.snapshot())) \
                    and self.acceptance(accept, logdir)[0]:
                # Restored carried work already passes: commit it without spending a model session.
                (logdir / "prompt.txt").write_text(prompt)
                stats = dict(exit=0, minutes=0.0, seconds=0.0, tool_calls=0, output_tokens=0, final="",
                             session=None, carried=True)
            else:
                try:
                    stats = self.run_dsh_retrying(prompt, logdir, tid, continuation)
                except BrokenSetup as exc:
                    self.board.comment(tid, f"runner: not started, DSH setup is broken: {exc}")
                    self.board.reclaim(tid, "DSH setup broken")
                    raise
            if self.infra_failure(stats):
                # The model never answered, so this says nothing about the card: release it and stop the runner,
                # since every other card would hit the same outage.
                self.board.comment(tid, f"runner: PAUSED, DSH produced no output after "
                                               f"{self.config.infra_retries} infra retries (exit {stats['exit']}); "
                                               "card not blocked, rerun once DSH is reachable")
                self.board.reclaim(tid, "DSH unreachable")
                raise Unreachable(f"{card.id}: DSH unreachable; see {logdir}/stderr.txt")
            nudge = 0
            while (stats["exit"] == 0 or stats.get("truncated")) \
                    and not any(f in allowed for f in self.changed(before, self.snapshot())):
                # A turn that ended after only reading, or that hit the output-token limit, is resumed with a nudge
                # to write, within the attempt's time budget.
                if any(f in allowed for f in self.changed(card_start, self.snapshot())) \
                        and self.acceptance(accept, logdir)[0]:
                    break
                left = min(run_s - (time.monotonic() - attempt_start), run_s - stats["seconds"])
                if left < self.config.min_nudge_s:
                    break
                nudge += 1
                text = TRUNCATED_NUDGE if stats.get("truncated") else NUDGE
                more = self.run_dsh(text.format(allowed=", ".join(allowed), accept=accept) + "\n" +
                                    self.evidence(logdir, allowed), logdir, session_id=stats.get("session"),
                                    tag=f"-nudge{nudge}", budget=left)
                stats = {**more, "minutes": round(stats["minutes"] + more["minutes"], 1),
                         "seconds": stats["seconds"] + more["seconds"],
                         "tool_calls": stats["tool_calls"] + more["tool_calls"],
                         "output_tokens": stats["output_tokens"] + more["output_tokens"], "nudges": nudge}
            if stats["exit"] == "stopped":
                # Park partial edits in the carry and revert them, so the tree is clean and the card resumes later.
                stats.update(attempt=attempt, acceptance="not run")
                self.save_carry(card, card_start, stats, logdir, model)
                partial = self.changed(card_start, self.snapshot())
                self.revert(partial)
                (logdir / "result.json").write_text(json.dumps({**stats, "at": now(), "parked_edits": partial}, indent=2))
                self.board.comment(tid, f"runner: stopped; attempt not counted; partial edits carried and "
                                               f"reverted: {partial}")
                self.board.reclaim(tid, "runner stopped")
                self.write_summary(card.id)
                raise Stopped(card.id)
            after_worker = self.snapshot()
            touched = self.changed(before, after_worker)
            outside = [f for f in touched if f not in allowed]
            if outside:
                self.revert(outside)
                after_worker = self.snapshot()
            ok, tail = self.acceptance(accept, logdir)
            # The acceptance run may create allowed files (keep them) or rewrite unrelated ones (revert those).
            after_accept = self.snapshot()
            noise = [f for f in self.changed(after_worker, after_accept) if f not in allowed]
            if noise:
                self.revert(noise)
            touched = sorted(set(touched) | {f for f in self.changed(after_worker, after_accept) if f in allowed})
            stats.update(attempt=attempt, model=model, effort=effort, touched=touched, reverted_outside_scope=outside,
                         reverted_acceptance_noise=noise, acceptance="PASS" if ok else "FAIL", accept_tail=tail[-3:],
                         at=now())
            (logdir / "result.json").write_text(json.dumps(stats, indent=2))
            log(json.dumps({k: v for k, v in stats.items() if k != "final"}))
            # Commit every in-scope change since the card started, so a retry that fixes one file keeps the rest.
            in_scope = [f for f in self.changed(card_start, self.snapshot()) if f in allowed]
            if ok and not outside and in_scope:
                self.git("add", "--", *in_scope)
                self.git("commit", "-q", "-m",
                         f"{card.task_title}\n\nWritten by {model} (DSH headless, effort {effort}); attempt {attempt}, "
                         f"{stats['minutes']} min, {stats['tool_calls']} tool calls, {stats['output_tokens']} output "
                         f"tokens.\nRunner re-ran acceptance: {accept}\n{tail[-1] if tail else ''}")
                shutil.rmtree(self.carry_dir(card.id), ignore_errors=True)
                sha = self.git("rev-parse", "--short", "HEAD")
                if self.config.land_to:
                    landed, problem = self.land(card, logdir)
                    if problem:
                        branch = self.park(card, sha)
                        log(f"{card.id}: PARKED on {branch}: {problem}")
                        self.board.comment(tid, f"runner: {problem}. The work is saved on branch {branch} "
                                                f"(commit {sha}); resolve with `git merge {branch}` on "
                                                f"{self.config.land_to}, and the runner completes the card.")
                        self.board.block(tid, f"runner: not merged into {self.config.land_to}; saved on {branch}")
                        return False
                    sha = landed
                summary = {k: stats[k] for k in ("minutes", "tool_calls", "output_tokens", "acceptance", "touched")}
                if not self.board.complete(tid, f"commit {sha}", f"{card.id} committed {sha}: " + json.dumps(summary)):
                    # The commit is what counts (done_ids); the next sync retries the board update.
                    log(f"{card.id}: committed {sha}, but the board refused completion: {self.board.last_error}")
                return True
            problems = []
            if outside:
                problems.append(f"You changed files outside the allowed list; they were reverted: {outside}.")
            if not in_scope:
                problems.append("No allowed file was changed.")
            if not ok:
                problems.append("Acceptance failed. Last output lines:\n" + "\n".join(tail))
            if self.config.resume_retries:
                retry = ("\nPREVIOUS ATTEMPT FAILED. Your in-scope edits are still in place; fix them rather than "
                         "starting over.\n" + "\n".join(problems) + "\n" + self.evidence(logdir, allowed))
                continuation = stats.get("session")
            else:
                retry = ("\nPREVIOUS ATTEMPT FAILED (this is a fresh session). Its in-scope edits are still in place; "
                         "continue them rather than starting over.\n" + "\n".join(problems) + "\n" +
                         self.evidence(logdir, allowed).split("\n", 1)[0] +
                         "\nDigest of the failed session (its notes and tool results; build on them, do not redo "
                         "them):\n" + self.handoff([logdir]))
                continuation = None
            self.save_carry(card, card_start, stats, logdir, model)
            self.board.comment(tid, "runner: attempt {} failed: {}".format(attempt, " ".join(problems)[:1500]))
            self.write_summary(card.id)
        # Blocked: the carry keeps the unfinished edits; reverting them keeps the tree clean for other cards.
        self.revert(self.changed(card_start, self.snapshot()))
        self.board.block(tid, "runner: attempts exhausted; see the card comments and carried work")
        return False

    # --- landing a worker's commit (managed worktrees) ---------------------------------------------------------

    @contextmanager
    def land_lock(self):
        """One landing at a time per repository, across every worker."""
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        with (common / "dsh-runner-land.lock").open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def checkout_of(self, branch: str) -> Path | None:
        """The worktree that has `branch` checked out, if any."""
        path = None
        for line in self.git("worktree", "list", "--porcelain").splitlines():
            if line.startswith("worktree "):
                path = Path(line[len("worktree "):])
            elif line == f"branch refs/heads/{branch}":
                return path
        return None

    def land(self, card: Card, logdir: Path) -> tuple[str, str]:
        """Bring this worker's card commit onto `land_to`: (short sha there, "") or ("", what went wrong).

        Merges `land_to` into the worker branch first, so `land_to` only ever fast-forwards and stays green.
        A ref is never moved under a checkout: a checkout of `land_to` is fast-forwarded by git itself, which
        refuses rather than overwrite local changes.
        """
        target = self.config.land_to
        with self.land_lock():
            old = self.git("rev-parse", target)
            work = self.git("rev-parse", "HEAD")
            merged = subprocess.run(["git", "-C", str(self.config.repo), "merge", "-q", "-m",
                                     f"dsh-runner: merge {target} before landing {card.id}", target],
                                    capture_output=True, text=True)
            if merged.returncode:
                files = self.git("diff", "--name-only", "--diff-filter=U", check=False).split()
                self.git("merge", "--abort", check=False)
                return "", f"merge conflict with {target} in {files or merged.stderr.strip()[-300:]}"
            if self.git("rev-parse", "HEAD") != work:
                ok, tail = self.acceptance(card.accept, logdir)
                self.git("reset", "-q", "--hard", "HEAD")
                self.git("clean", "-qfd")
                if not ok:
                    return "", f"acceptance fails after merging {target}: {tail[-1] if tail else ''}"
            new = self.git("rev-parse", "HEAD")
            checkout = self.checkout_of(target)
            if checkout is not None:
                moved = subprocess.run(["git", "-C", str(checkout), "merge", "-q", "--ff-only", new],
                                       capture_output=True, text=True)
                if moved.returncode:
                    return "", f"could not fast-forward {target} in {checkout}: {moved.stderr.strip()[-300:]}"
            elif subprocess.run(["git", "-C", str(self.config.repo), "update-ref", f"refs/heads/{target}", new, old],
                                capture_output=True).returncode:
                return "", f"{target} moved while landing"
            return self.git("rev-parse", "--short", new), ""

    def park(self, card: Card, sha: str) -> str:
        """Save the card's commit on dsh/parked/<id> and put the worker back on `land_to`. Nothing is lost."""
        branch = f"dsh/parked/{card.id}"
        self.git("branch", "-f", branch, sha)
        self.git("reset", "-q", "--hard", self.config.land_to)
        return branch

    def others_working(self, tasks: dict) -> list[str]:
        """Cards that a live runner on this host is working on right now (its card lock is held)."""
        busy = []
        for cid, task in tasks.items():
            if task.get("status") == "running" and task.get("assignee") == self.config.assignee:
                handle = self.card_lock(cid)
                if handle is None:
                    busy.append(cid)
                else:
                    handle.close()
        return busy

    def wait_for_others(self, busy: list[str]) -> None:
        log(f"other runners are working on {busy}; waiting for them")
        deadline = time.time() + min(60, self.config.poll_s * 20)
        while time.time() < deadline and not self.stop_requested():
            time.sleep(min(3, self.config.poll_s))

    # --- main loop --------------------------------------------------------------------------------------------

    def prepare(self) -> None:
        # A managed worker first catches up with what the other workers landed.
        for source in (self.config.land_to, self.config.planner_branch):
            if source and self.git("rev-parse", "--verify", "-q", source, check=False):
                ahead = self.git("rev-list", "--count", f"HEAD..{source}")
                if ahead != "0":
                    self.git("merge", "-q", "--no-edit", source)
                    log(f"merged {ahead} commit(s) from {source}")
        if self.config.setup:
            # Install dependencies outside DSH, which may run without network access.
            subprocess.run(self.config.setup, cwd=self.config.repo, env=self.config.worker_env(), check=True)

    def candidates(self, cards: dict[str, Card], tasks: dict, only: str | None) -> tuple[list[Card], str]:
        """Runnable cards in order (dependencies landed, not blocked, not a gate, valid), or why there are none."""
        done = self.done_ids(tasks, cards)
        landed = self.landed_ids(cards)
        pending = [card for cid, card in sorted(cards.items()) if cid not in done]
        if only:
            pending = [card for card in pending if card.id == only]
        ready, merging = [], {}
        for card in pending:
            if not all(d in done for d in card.depends) or tasks.get(card.id, {}).get("status") == "blocked":
                continue
            if waiting := self.unmerged(card, done, landed, tasks):
                merging[card.id] = waiting
            else:
                ready.append(card)
        if not ready:
            if merging:
                return [], f"waiting for dependencies to be merged into {self.config.branch}: {merging}"
            return [], f"no ready cards; pending: {[c.id for c in pending]}"
        runnable = [card for card in ready if not card.gate]
        if not runnable:
            return [], f"stopping at gate(s): {[c.id for c in ready]}"
        valid = []
        for card in runnable:
            gaps = self.invalid_card(card)
            if not gaps:
                valid.append(card)
            elif card.id not in self.held:
                self.held.add(card.id)
                tid = tasks[card.id]["id"]
                self.board.comment(tid, f"runner: HELD until the card is fixed: {gaps}")
                self.board.block(tid, "runner: invalid acceptance inputs")
                log(f"held {card.id}: {gaps}")
        return valid, "" if valid else f"no runnable cards; held: {sorted(self.held)}"

    def claim_next(self, runnable: list[Card], tasks: dict):
        """Claim the first card no other runner owns: (card, task, lock handle, cards busy elsewhere)."""
        busy = []
        for card in runnable:
            if card.id in self.attempted:
                continue
            task = tasks.get(card.id)
            if task is None:
                sys.exit(f"card {card.id} missing on board {self.config.board}")
            handle = self.card_lock(card.id)
            if handle is None:
                busy.append(card.id)
                continue
            tid = task["id"]
            if task.get("status") == "running":
                if task.get("assignee") != self.config.assignee:
                    handle.close()
                    busy.append(card.id)
                    continue
                # Running with our assignee but no live runner holds its lock: the runner died; take it over.
                log(f"{card.id}: claimed by a runner that is gone; reclaiming")
                self.board.reclaim(tid, "stale claim: its runner exited")
                self.board.promote(tid)
            if not self.board.claim(tid, self.claim_ttl()):
                status = self.board.tasks().get(card.id, {}).get("status")
                if status == "running":
                    # Lost the race to a runner on another host (local runners are kept out by the card lock).
                    handle.close()
                    busy.append(card.id)
                    continue
                log(f"{card.id}: board claim refused (status {status}); running it anyway")
            return card, task, handle, busy
        return None, None, None, busy

    def run(self, once: bool = False, only: str | None = None) -> int:
        if self.git("branch", "--show-current") != self.config.branch:
            sys.exit(f"{self.config.repo} must be on branch {self.config.branch}")
        self.config.log_path.mkdir(parents=True, exist_ok=True)
        previous = {}

        def interrupt(signum, frame):
            if self.interrupted:  # a second Ctrl-C: give up on a clean stop
                raise KeyboardInterrupt
            self.interrupted = True
            log("interrupted: stopping after parking the current card")

        if threading.current_thread() is threading.main_thread():
            previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            return self.loop(once, only)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def loop(self, once: bool, only: str | None) -> int:
        while True:
            if self.interrupted:
                return 0
            if self.config.stop_file.exists():
                log("STOP file present")
                return 0
            if self.config.pause_file.exists():
                log(f"paused by {self.config.pause_file}; waiting")
                time.sleep(min(30, self.config.poll_s * 10))
                continue
            dirty = self.dirty()
            if dirty:
                sys.exit(f"working tree dirty, refusing to run: {dirty}")
            self.prepare()
            cards = load_cards(self.config.cards_path, self.config.card_pattern)
            tasks = self.sync_board(cards)
            runnable, reason = self.candidates(cards, tasks, only)
            if not runnable:
                # A card still running elsewhere may unlock dependents; wait for it rather than exiting.
                if not once and (busy := self.others_working(tasks)):
                    self.wait_for_others(busy)
                    continue
                log(reason)
                return 0
            card = None
            try:
                with self.model_slot() as slot:
                    if slot is None:
                        continue
                    # Another runner may have taken cards while this one waited for the slot.
                    runnable, reason = self.candidates(cards, self.board.tasks(), only)
                    card, task, handle, busy = self.claim_next(runnable, self.board.tasks())
                    if card is not None:
                        try:
                            if len(self.base.model_slots()) > 1:
                                log(f"{card.id}: on model slot {slot.lock} (DSH_HOME {slot.home})")
                            self.attempted.add(card.id)
                            ok = self.run_card(card, task)
                        finally:
                            handle.close()
            except Stopped:
                log(f"{card.id if card else 'runner'}: stopped")
                return 0
            except Unreachable as exc:
                log(str(exc))
                return 3
            except BrokenSetup as exc:
                log(f"{card.id}: {exc}; fix the setup (dsh-runner check) and rerun")
                return 1
            if card is None:
                if not busy or once:
                    again = [c.id for c in runnable if c.id in self.attempted]
                    if again:
                        log(f"stopping: {again} already ran in this run but the board still shows them open "
                            "(see the card comments); fix the board and rerun")
                    else:
                        log(reason or f"nothing to claim; other runners hold {busy}")
                    return 0
                self.wait_for_others(busy)
                continue
            if not ok:
                log(f"{card.id} not completed; continuing with other ready cards")
            if once or only:
                return 0


def is_bytecode(name: str) -> bool:
    """Python caches written by test runs are never worker edits, ignored by git or not."""
    return "__pycache__" in Path(name).parts or name.endswith((".pyc", ".pyo"))


def kill_group(process: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=20)
            return
        except subprocess.TimeoutExpired:
            pass
