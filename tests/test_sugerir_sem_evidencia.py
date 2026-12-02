import hashlib
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import pipeline_produtos as core
from tools import sugerir_sem_evidencia as tool


class SugerirSemEvidenciaTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")
        pairs = sorted(p for p in self.rules.valid_pairs if p[0] != "OTHERS")
        self.pair = pairs[0]

    def _final(self):
        cat, fam = self.pair
        rows = [
            {"Marca": "Czerweny", "Modelo": f"3SHF{i}00", "Category General": cat, "FAMILY": fam,
             "Próxima Ação": "DOUBLE_CHECK", "Status": ""} for i in range(11, 15)
        ]
        rows.append({"Marca": "Czerweny", "Modelo": "3SHF1500", "Category General": "", "FAMILY": "",
                     "Próxima Ação": tool.NO_EVIDENCE_ACTION, "Status": tool.NO_EVIDENCE_STATUS})
        rows.append({"Marca": "Cytech", "Modelo": "INTERNAL FAN 5000W", "Category General": "", "FAMILY": "",
                     "Próxima Ação": tool.NO_EVIDENCE_ACTION, "Status": tool.NO_EVIDENCE_STATUS})
        rows.append({"Marca": "Zzz", "Modelo": "Q9", "Category General": "", "FAMILY": "",
                     "Próxima Ação": tool.NO_EVIDENCE_ACTION, "Status": tool.NO_EVIDENCE_STATUS})
        return pd.DataFrame(rows)

    def test_suggestions_siblings_text_and_none(self):
        out = {r["Modelo"]: r for r in tool.build_suggestions(self._final(), self.rules, prior=None)}
        sib = out["3SHF1500"]
        self.assertEqual(sib["Sugestao 1"], f"{self.pair[0]} | {self.pair[1]}")
        self.assertIn("irmaos_serie", sib["Fontes 1"])
        self.assertEqual(sib["Concordancia"], "MEDIA")
        self.assertIn("texto_modelo", out["INTERNAL FAN 5000W"]["Fontes 1"])
        self.assertEqual(out["Q9"]["Concordancia"], "SEM_SUGESTAO")

    def test_cli_is_read_only(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            final = Path(tmp) / "final.xlsx"
            self._final().to_excel(final, index=False)
            before = hashlib.sha256(final.read_bytes()).hexdigest()
            out = Path(tmp) / "sug.xlsx"
            self.assertEqual(tool.main(["--final", str(final), "--out", str(out)]), 0)
            self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(), before)
            sheets = pd.ExcelFile(out).sheet_names
            self.assertEqual(sheets, ["Sugestoes", "Resumo"])

    def test_pipeline_hook_writes_next_to_final_and_keeps_it(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            final = Path(tmp) / "Base Final.xlsx"
            self._final().to_excel(final, index=False)
            before = hashlib.sha256(final.read_bytes()).hexdigest()
            info = core.write_no_evidence_suggestions(final, {}, self.rules)
            self.assertEqual(Path(info["file"]).parent, final.parent)
            self.assertEqual(info["total"], 3)
            self.assertEqual(info["tfidf"], "desligado")
            self.assertTrue(Path(info["file"]).is_file())
            self.assertEqual(hashlib.sha256(final.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
