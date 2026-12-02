import sys
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import avaliar_prior_marca as tool  # noqa: E402


def row(brand, model, tipo, fam, bi="OK"):
    return {"Marca": brand, "Modelo": model, "O que é (Tipo)": tipo,
            "Category General": "OTHERS", "FAMILY": fam, "Status": "Script",
            "Revisão": "VALIDADO", "Revisão B.I": bi}


class BrandPriorToolTests(unittest.TestCase):
    def test_leave_one_out_accuracy_coverage_and_pending_hint(self):
        rows = [row("ACME", f"A{i}", "DRILL", "DRILLERS") for i in range(6)]
        rows += [row("MIXED", "M1", "FAN", "FAN"), row("MIXED", "M2", "DRILL", "DRILLERS"),
                 row("MIXED", "M3", "PUMP", "PUMPS"), row("MIXED", "M4", "FAN", "FAN")]
        rows += [row("RARE", "R1", "FAN", "FAN")]                     # suporte < 3
        rows += [{"Marca": "ACME", "Modelo": "P1", "O que é (Tipo)": "", "FAMILY": "",
                  "Status": "Script", "Revisão": "REVISAR", "Revisão B.I": ""},
                 {"Marca": "NEW", "Modelo": "P2", "O que é (Tipo)": "", "FAMILY": "",
                  "Status": "Script", "Revisão": "REVISAR", "Revisão B.I": ""}]
        result = tool.evaluate(pd.DataFrame(rows), min_support=3)
        self.assertEqual(result["aceitas_gold"], 11)
        # ACME rows: always predicted DRILL from the other 5 -> 100%
        # MIXED rows: 3 others each; truth is minority/tied for some -> not 100%
        t = result["tipo_por_marca"]
        self.assertEqual(t["cobertura_%"], round(100.0 * 10 / 11, 1))   # RARE excluded
        self.assertLess(t["acerto_top1_%"], 100.0)
        self.assertGreater(t["acerto_top1_%"], 50.0)
        # pending: ACME has a safe hint, NEW does not
        self.assertEqual(result["pendentes"], 2)
        self.assertEqual(result["pendentes_com_dica_segura"], 1)
        self.assertEqual(result["pendentes_com_dica_segura_%"], 50.0)

    def test_missing_columns_fail_clearly(self):
        with self.assertRaises(RuntimeError):
            tool.evaluate(pd.DataFrame([{"Marca": "A"}]))


if __name__ == "__main__":
    unittest.main()
