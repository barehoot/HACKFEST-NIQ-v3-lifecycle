"""Loads the two model-free modules the portal shares with agents/ -- the seeded-error pack
(agents/seeded_error.py) and the document text extractor (agents/resume_parser.py) -- by file path,
under private module names. agents/ is never put on sys.path here, so its top-level `security`
module can't shadow anything in the portal."""
from __future__ import annotations

import importlib.util
import sys
from functools import lru_cache
from pathlib import Path

AGENTS_DIR = Path(__file__).resolve().parents[2] / "agents"


@lru_cache(maxsize=None)
def load(name: str):
    module_name = f"talent360i_agent_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, AGENTS_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def seeded_error():
    return load("seeded_error")


def resume_parser():
    return load("resume_parser")
