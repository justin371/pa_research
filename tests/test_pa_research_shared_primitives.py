"""Unit tests for shared filesystem integrity, docs validation, and batch replay equivalence."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pa_research_backtest._fs import (
    canonical_csv_sha256,
    check_output_paths,
    publish_directory_no_replace,
    sha256_bytes,
    sha256_file,
)
from pa_research_backtest.contracts import load_contracts, load_prices
from pa_research_backtest.docs_validator import validate_repo_docs
from pa_research_backtest.replay import run_contract, run_contracts


REPO_ROOT = Path(__file__).resolve().parents[1]


class SharedFilesystemPrimitivesTests(unittest.TestCase):
    def test_sha256_file_streams_and_matches_bytes(self):
        payload = b"PA_RESEARCH_CHUNK_TEST\n" * 60_000  # > 1 MB across multiple reads
        with TemporaryDirectory() as directory:
            target = Path(directory) / "large.bin"
            target.write_bytes(payload)
            self.assertEqual(sha256_file(target), hashlib.sha256(payload).hexdigest())
            self.assertEqual(sha256_bytes(payload), sha256_file(target))

    def test_canonical_csv_sha256_normalizes_line_endings(self):
        lf = b"a,b\n1,2\n3,4\n"
        crlf = b"a,b\r\n1,2\r\n3,4\r\n"
        cr = b"a,b\r1,2\r3,4\r"
        self.assertEqual(canonical_csv_sha256(lf), canonical_csv_sha256(crlf))
        self.assertEqual(canonical_csv_sha256(lf), canonical_csv_sha256(cr))

    def test_check_output_paths_rejects_overlap_and_hardlinks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            src = root / "in.csv"
            src.write_text("x\n", encoding="utf-8")
            alias = root / "out.csv"
            os.link(src, alias)
            with self.assertRaisesRegex(ValueError, "overlap"):
                check_output_paths([src], [alias])
            with self.assertRaisesRegex(ValueError, "overlap"):
                check_output_paths([], [root / "dup.json", root / "dup.json"])

    def test_publish_directory_no_replace_moves_once_and_refuses_existing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "stage1"
            staging.mkdir()
            (staging / "artifact.txt").write_text("ok\n", encoding="utf-8")
            dest = root / "published"
            publish_directory_no_replace(staging, dest)
            self.assertFalse(staging.exists())
            self.assertEqual((dest / "artifact.txt").read_text(encoding="utf-8"), "ok\n")

            staging2 = root / "stage2"
            staging2.mkdir()
            (staging2 / "artifact.txt").write_text("new\n", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                publish_directory_no_replace(staging2, dest)
            self.assertEqual((dest / "artifact.txt").read_text(encoding="utf-8"), "ok\n")


class BatchReplayEquivalenceTests(unittest.TestCase):
    def test_run_contracts_matches_individual_run_contract_exactly(self):
        bt = REPO_ROOT / "research" / "backtesting"
        prices = load_prices(bt / "hl_large_prices_2026-08-27.csv")
        contracts = load_contracts(bt / "hl_large_contracts_2026-08-27.csv")
        batched = run_contracts(contracts, prices, commission=0.001, spread=0.0005)
        individual = [
            run_contract(contract, prices, commission=0.001, spread=0.0005)
            for contract in contracts
        ]
        self.assertEqual(batched, individual)


class PythonDocsValidatorTests(unittest.TestCase):
    def test_python_docs_validator_passes_current_repository(self):
        errors, md_count, link_count = validate_repo_docs(REPO_ROOT)
        self.assertEqual(errors, [])
        self.assertGreater(md_count, 300)
        self.assertGreater(link_count, 1000)


if __name__ == "__main__":
    unittest.main()
