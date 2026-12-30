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

# Read-only market data SDKs (such as Futu OpenQuoteContext) are permitted.
# Trade execution / order placement symbols remain prohibited across the research repo.
BLOCKED_EXECUTION_SYMBOLS = {
    "OpenCNTradeContext",
    "OpenFutureTradeContext",
    "OpenHKTradeContext",
    "OpenSecTradeContext",
    "OpenUSTradeContext",
    "cancel_order",
    "modify_order",
    "place_order",
    "unlock_trade",
}


def referenced_symbols(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


class PaResearchScopeBoundaryTests(unittest.TestCase):
    def test_executable_code_has_no_order_execution_calls(self):
        violations = {
            f"{path.relative_to(REPO_ROOT)}: {sym}"
            for directory in EXECUTABLE_ROOTS
            for path in directory.rglob("*.py")
            for sym in referenced_symbols(path) & BLOCKED_EXECUTION_SYMBOLS
        }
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
