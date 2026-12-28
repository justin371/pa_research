import ast
from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
EXECUTABLE_ROOTS = (
    REPO_ROOT / "pa_research_backtest",
    REPO_ROOT / "pa_research_expert",
    REPO_ROOT / "pa_research_screener",
    REPO_ROOT / "scripts",
)
BLOCKED_IMPORT_ROOTS = {
    "alpaca",
    "binance",
    "broker",
    "futu",
    "httpx",
    "ib",
    "ib_insync",
    "ibkr",
    "mcp",
    "moomoo",
    "requests",
    "socket",
    "urllib",
    "websocket",
}

# Only the dedicated read-only public OHLCV fetcher may import stdlib `urllib`
# for historical Daily bars; broker, order, and execution imports remain blocked everywhere.
READ_ONLY_MARKET_FETCH_MODULES = {
    Path("pa_research_screener/market_fetch.py"),
}
READ_ONLY_ALLOWED_IMPORTS = {"urllib"}


def imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".", 1)[0])
    return roots


class PaResearchScopeBoundaryTests(unittest.TestCase):
    def test_executable_code_has_no_external_market_or_execution_imports(self):
        violations = set()
        for directory in EXECUTABLE_ROOTS:
            for path in directory.rglob("*.py"):
                rel = path.relative_to(REPO_ROOT)
                blocked = BLOCKED_IMPORT_ROOTS
                if rel in READ_ONLY_MARKET_FETCH_MODULES:
                    blocked = BLOCKED_IMPORT_ROOTS - READ_ONLY_ALLOWED_IMPORTS
                for root in imported_roots(path) & blocked:
                    violations.add(f"{rel}: {root}")
        self.assertEqual(violations, set())

    def test_backtesting_dependencies_are_research_only_and_pinned(self):
        requirements = REPO_ROOT / "requirements-backtesting.txt"
        dependencies = [
            line.split("#", 1)[0].strip()
            for line in requirements.read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()
        ]
        self.assertEqual(
            dependencies,
            ["backtesting==0.6.6", "matplotlib==3.10.9"],
        )

    def test_docs_do_not_reintroduce_external_v1_authority_marker(self):
        violations = set()
        for path in REPO_ROOT.rglob("*.md"):
            if ".codex" in path.relative_to(REPO_ROOT).parts:
                continue
            content = path.read_text(encoding="utf-8")
            if re.search(r"\bV1\.\d+\b", content, flags=re.IGNORECASE):
                violations.add(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(violations, set())


if __name__ == "__main__":
    unittest.main()
