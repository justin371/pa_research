"""Isolated fixtures and cross-platform validator runners for PA Research tests."""

from __future__ import annotations

from contextlib import contextmanager
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


REPO_ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def isolated_repo():
    """Copy a fresh fixture without Git, runtimes or private task artifacts."""
    with tempfile.TemporaryDirectory(prefix="pa-doc-validator-") as directory:
        root = Path(directory) / "repo"
        shutil.copytree(
            REPO_ROOT,
            root,
            ignore=shutil.ignore_patterns(
                ".git", ".codex", ".venv", "node_modules", "__pycache__", "*.pyc"
            ),
        )
        yield root


def load_script_module(name: str, path: Path):
    """Load a standalone script file as a module under an explicit name."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run_docs_validator(root: Path) -> subprocess.CompletedProcess[str]:
    """Run the cross-platform Python documentation validator."""
    command = [
        sys.executable,
        str(root / "scripts" / "validate_pa_research_docs.py"),
        "--repo-root",
        str(root),
    ]
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
