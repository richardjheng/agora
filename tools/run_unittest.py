"""Run unittest module names and failure IDs relative to the tests directory."""

from pathlib import Path
import sys
import unittest


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "tests"), str(root)]
    unittest.main(module=None)
