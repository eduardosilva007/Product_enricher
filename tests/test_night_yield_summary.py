"""PASS/COMPLETE must not be read as "classified": yield is reported by reason."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import pipeline_produtos as core
from tests import test_central_cache_nightly_50 as fixture_module


class NightYieldSummaryTests(unittest.TestCase):
    def test_yield_separates_classified_unresolved_and_no_evidence(self):
        helper = fixture_module.CentralCacheProjectionTests()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            originals, staged = helper.make_baselines(tmp)
            pairs = {
                "okb|classified": ("OKB", "CLASSIFIED"),
                "okb|unresolved": ("OKB", "UNRESOLVED"),
                "okb|noevidence": ("OKB", "NOEVIDENCE"),
                "okb|norecord": ("OKB", "NORECORD"),
                "old|locked": ("OLD", "LOCKED"),
            }
            no_target = {"results": [{"title": "Crypto price", "url": "http://x"}],
                         "_collection": {"state": "NO_TARGET_EVIDENCE",
                                         "curated_results": []}}
            curated = {"results": [],
                       "_collection": {"state": "READY_FOR_CLASSIFICATION",
                                       "curated_results": [
                                           {"title": "T", "url": "http://t"}]}}
            raw = [("OKB", "CLASSIFIED", curated), ("OKB", "UNRESOLVED", curated),
                   ("OKB", "NOEVIDENCE", no_target), ("OKB", "NORECORD", curated),
                   ("OLD", "LOCKED", no_target)]
            records = [
                {"Marca": "OKB", "Modelo": "CLASSIFIED", "O que é (Tipo)": "DRILL",
                 "Category General": "OTHERS", "FAMILY": "DRILLERS",
                 "Resolution State": "CLASSIFIED_CLEF"},
                {"Marca": "OKB", "Modelo": "UNRESOLVED", "O que é (Tipo)": "REVISAR",
                 "Resolution State": "REVIEW_CACHE_EVIDENCE"},
            ]
            result = core._night_stage_output_only_canonical(
                originals, staged, pairs, raw, records,
                SimpleNamespace(version="t", hash="h"))
            self.assertEqual(result["yield"], {
                "classified": 1, "review_unresolved": 1, "no_target_evidence": 1,
                "other_without_output": 1, "protected_unchanged": 1})
            final, _ = core._read_business_sheet(staged["final"])
            self.assertEqual(list(final.columns), core.BASELINE_PUBLIC_COLUMNS)

            def row(model):
                return final.loc[final["Modelo"] == model].iloc[0]
            # No source about the SKU -> explicit; never looks like a failed classification.
            self.assertEqual(row("NOEVIDENCE")["Próxima Ação"], "REVISAR_MANUAL_SEM_EVIDENCIA")
            self.assertTrue(pd.isna(row("NOEVIDENCE")["Category General"]))
            # Evidence existed but did not close: stays in evidence review.
            self.assertEqual(row("UNRESOLVED")["Próxima Ação"], "REVISAR_EVIDENCIA_CACHE")
            self.assertEqual(row("NORECORD")["Próxima Ação"], "REVISAR_EVIDENCIA_CACHE")
            self.assertEqual(row("CLASSIFIED")["Próxima Ação"], "DOUBLE_CHECK")
            self.assertEqual(row("LOCKED")["Revisão B.I"], "OK")

            line = core._yield_summary_line(result)
            self.assertIn("classificados: 1/5 (20.0%)", line)
            self.assertIn("sem evidencia do SKU: 1", line)
            self.assertIn("com evidencia, sem fechamento (revisar): 1", line)

    def test_summary_line_is_empty_without_yield(self):
        self.assertEqual(core._yield_summary_line({}), "")
        self.assertEqual(core._yield_summary_line({"yield": {}}), "")


if __name__ == "__main__":
    unittest.main()
