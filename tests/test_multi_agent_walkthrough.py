"""The end-to-end multi-agent walkthrough runs through the CLI and ends with verify OK."""

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class MultiAgentWalkthroughTest(unittest.TestCase):
    def test_walkthrough_passes(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "multi_agent_walkthrough.py")],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("WALKTHROUGH PASSED", proc.stdout)
        self.assertIn("verify OK", proc.stdout)

    def test_walkthrough_refuses_existing_directory(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "multi_agent_walkthrough.py"), "--dir", str(ROOT)],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
