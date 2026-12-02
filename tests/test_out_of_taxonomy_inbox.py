"""Items with evidence but no canonical TYPE go to ONE accumulated review inbox."""
import inspect
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import pipeline_produtos as core


def other_record(brand, model, title, jev_type="OTHER", pair="OTHERS | CENTRIFUGAL PUMP"):
    return {
        "Marca": brand, "Modelo": model, "Resolution State": "REVIEW_CACHE_EVIDENCE",
        "Motivo": (f"JEV structured choice; type={jev_type}; taxonomy={pair} | "
                   "Clef não fechou TYPE + taxonomia válidos. Nenhuma segunda consulta automática foi executada."),
        "Clef Type Top2": "LIFT PUMP", "Clef Type Probability": 0.92,
        "Semantic Type Candidates": "LIFT PUMP | WATERPUMP | FUEL PUMP",
        "Título Real": title, "Fonte URL": "http://x/" + model,
        "Classification Identity": "STRONG",
    }


class OutOfTaxonomyInboxTests(unittest.TestCase):
    def test_only_other_or_insufficient_type_with_evidence_is_listed(self):
        records = [
            other_record("CRYOSTAR", "GBS 1", "Transfer pump GBS"),
            other_record("CTC", "8257", "ELECTROVENTILADOR", jev_type="INSUFFICIENT", pair="OTHER"),
            # classified: never in the inbox
            {"Marca": "CROWN", "Modelo": "813941", "Resolution State": "CLASSIFIED_CLEF",
             "Motivo": "JEV structured choice; type=FAN MODULE; taxonomy=OTHERS | RADIAL FAN"},
            # no JEV call (gate): no type=, not in the inbox
            {"Marca": "CSF", "Modelo": "AS60", "Resolution State": "REVIEW_CACHE_EVIDENCE",
             "Motivo": "Clef não chamado: nenhuma fonte PROBABLE/STRONG do SKU alvo"},
        ]
        rows = core._out_of_taxonomy_rows(records, "camp1")
        self.assertEqual([(r["Marca"], r["Tipo JEV"]) for r in rows],
                         [("CRYOSTAR", "OTHER"), ("CTC", "INSUFFICIENT")])
        self.assertEqual(rows[0]["Par taxonomia JEV"], "OTHERS | CENTRIFUGAL PUMP")
        self.assertEqual(rows[1]["Par taxonomia JEV"], "OTHER")
        self.assertEqual(rows[0]["Segunda opção (tipo)"], "LIFT PUMP")
        self.assertEqual(rows[0]["Título Real"], "Transfer pump GBS")

    def test_inbox_accumulates_dedupes_and_summarises_by_brand(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "Caixa.xlsx"
            first = core.update_out_of_taxonomy_inbox(path, [
                other_record("CRYOSTAR", "GBS 1", "Transfer pump GBS"),
                other_record("CRYOSTAR", "GBS 2", "Transfer pump GBS 2"),
                other_record("CROSGROB", "CG 2080", "Stirrer blade", pair="OTHER"),
            ], "c1")
            self.assertEqual((first["added_or_updated"], first["total"]), (3, 3))
            second = core.update_out_of_taxonomy_inbox(path, [
                other_record("CRYOSTAR", "GBS 1", "Transfer pump GBS (novo titulo)"),
                other_record("CTC", "8257", "ELECTROVENTILADOR", pair="OTHER"),
            ], "c2")
            self.assertEqual((second["added_or_updated"], second["total"]), (2, 4))
            items = pd.read_excel(path, sheet_name="Itens", dtype=object, keep_default_na=False)
            self.assertEqual(len(items), 4)
            gbs1 = items[items["Modelo"] == "GBS 1"].iloc[0]
            self.assertEqual(gbs1["Campanha"], "c2")  # newest wins
            self.assertEqual(gbs1["Título Real"], "Transfer pump GBS (novo titulo)")
            summary = pd.read_excel(path, sheet_name="Resumo por marca", dtype=object, keep_default_na=False)
            self.assertEqual(summary.iloc[0]["Marca"], "CRYOSTAR")
            self.assertEqual(int(summary.iloc[0]["Itens"]), 2)

    def test_empty_records_still_produce_a_valid_workbook(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "Caixa.xlsx"
            result = core.update_out_of_taxonomy_inbox(path, [], "c0")
            self.assertEqual(result["total"], 0)
            self.assertEqual(list(pd.read_excel(path, sheet_name="Itens").columns),
                             core._OUT_OF_TAXONOMY_COLUMNS)

    def test_unreadable_existing_inbox_is_never_overwritten(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = Path(tmp) / "Caixa.xlsx"
            path.write_bytes(b"not an excel file")
            with self.assertRaises(RuntimeError):
                core.update_out_of_taxonomy_inbox(
                    path, [other_record("A", "B", "t")], "c1")
            self.assertEqual(path.read_bytes(), b"not an excel file")

    def test_promotion_wires_inbox_as_non_fatal_report(self):
        source = inspect.getsource(core.overnight_promote_campaign)
        self.assertIn("update_out_of_taxonomy_inbox(", source)
        # auxiliary: the call sits inside try/except so it cannot fail a commit
        self.assertLess(source.index("try:\n            inbox = update_out_of_taxonomy_inbox"),
                        source.index('"status": "COMMITTED"'))
        self.assertIn("except Exception as exc:", source)


if __name__ == "__main__":
    unittest.main()
