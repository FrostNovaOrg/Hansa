"""Load the project map kit's tests for unittest and hansa's parallel runner."""

import importlib
from pathlib import Path


def load_tests(loader, tests, pattern):
    for path in sorted(Path(__file__).resolve().parent.glob("test_*.py")):
        tests.addTests(loader.loadTestsFromModule(importlib.import_module(f".{path.stem}", __name__)))
    return tests
