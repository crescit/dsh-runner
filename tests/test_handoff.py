import json
import tempfile
import types
import unittest
from pathlib import Path

from dsh_runner.config import Config
from dsh_runner.driver import Driver


def driver(limit=8000):
    d = Driver.__new__(Driver)
    d.config = types.SimpleNamespace(handoff_chars=limit)
    return d


def write_events(logdir: Path, events):
    logdir.mkdir(parents=True, exist_ok=True)
    (logdir / "events.ndjson").write_text("\n".join(json.dumps(e) for e in events) + "\n")


class Handoff(unittest.TestCase):
    def test_notes_and_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "attempt-1"
            write_events(log, [
                {"type": "thinking", "text": "The first doubles are   unit normals."},
                {"type": "tool_call", "callId": "a", "tool": "bash", "input": {"command": "python3 dump.py"}},
                {"type": "tool_result", "callId": "a", "result": "faces at 0x1234\nstride 52"},
                {"type": "final", "text": "Ran out of time."},
            ])
            text = driver().handoff([log])
        self.assertIn("- The first doubles are unit normals.", text)
        self.assertIn("bash: python3 dump.py\n  -> faces at 0x1234 stride 52", text)
        self.assertIn("final message: Ran out of time.", text)

    def test_early_notes_survive_many_steps(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "attempt-1"
            events = [{"type": "thinking", "text": "KEY FINDING early"}]
            for k in range(200):
                events += [{"type": "tool_call", "callId": str(k), "tool": "bash", "input": {"command": f"step {k}"}},
                           {"type": "tool_result", "callId": str(k), "result": "x" * 300}]
            write_events(log, events)
            text = driver(4000).handoff([log])
        self.assertIn("KEY FINDING early", text)
        self.assertIn("step 199", text)
        self.assertLessEqual(len(text), 4200)

    def test_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(driver().handoff([Path(tmp)]), "")

    def test_defaults(self):
        self.assertFalse(Config.__dataclass_fields__["resume_retries"].default)


if __name__ == "__main__":
    unittest.main()
