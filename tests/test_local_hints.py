import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import local_hints
import pipeline_produtos as core

PAIRS = {("POWER TOOLS", "DRILLS"), ("OUTDOOR", "BLOWERS")}


def _gold(path):
    rows = []
    for i in range(6):
        rows.append(("Bosch", f"GSB {100+i}", "POWER TOOLS", "DRILLS"))
        rows.append(("Stihl", f"BG {50+i}", "OUTDOOR", "BLOWERS"))
    rows.append(("X", "Y1", "OTHERS", "OTHERS"))
    pd.DataFrame(rows, columns=["Marca", "Modelo", "Category General", "FAMILY"]).to_excel(path, index=False)


class GoldPriorTests(unittest.TestCase):
    def test_top_pairs_and_cache(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            gold = Path(tmp) / "gold.xlsx"
            _gold(gold)
            prior = local_hints.GoldPrior(str(gold), PAIRS, cache_dir=str(Path(tmp) / "c"))
            self.assertTrue(prior.available, prior.reason)
            self.assertEqual(prior.top_pairs("Bosch", "GSB 999", 1)[0][0], "POWER TOOLS | DRILLS")
            self.assertEqual(prior.top_pairs("Stihl", "BG 77", 1)[0][0], "OUTDOOR | BLOWERS")
            again = local_hints.GoldPrior(str(gold), PAIRS, cache_dir=str(Path(tmp) / "c"))
            self.assertTrue(again.available)
            self.assertEqual(len(list((Path(tmp) / "c").glob("*.pkl"))), 1)

    def test_reviewed_aliases_recover_variant_labels(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            gold = Path(tmp) / "gold.xlsx"
            rows = [("Philips", f"HD{i}", "OTHERS", "AIRFRYER") for i in range(4)]
            rows += [("Bosch", f"GSB {i}", "POWER TOOLS", "DRILLS") for i in range(4)]
            pd.DataFrame(rows, columns=["Marca", "Modelo", "Category General", "FAMILY"]).to_excel(gold, index=False)
            valid = PAIRS | {("OTHERS", "AIR FRYER")}
            prior = local_hints.GoldPrior(str(gold), valid, cache_dir=str(Path(tmp) / "c"))
            self.assertTrue(prior.available, prior.reason)
            self.assertEqual(prior.top_pairs("Philips", "HD9", 1)[0][0], "OTHERS | AIR FRYER")
            semalias = local_hints.GoldPrior(str(gold), valid, cache_dir=str(Path(tmp) / "c2"),
                                             aliases_path=str(Path(tmp) / "inexistente.json"))
            self.assertFalse(semalias.available)  # sem alias, AIRFRYER nao e par valido

    def test_missing_gold_degrades(self):
        prior = local_hints.GoldPrior("/nao/existe.xlsx", PAIRS)
        self.assertFalse(prior.available)
        self.assertEqual(prior.top_pairs("a", "b"), [])

    def test_gliner_missing_degrades(self):
        g = local_hints.GlinerTypeHints("/nao/existe")
        self.assertEqual(g.extract("Electroventilador CTC 8257"), [])
        self.assertFalse(g.available)


    def test_gliner2_api_dedup_and_normalise(self):
        g = local_hints.GlinerTypeHints("x")
        g._tried, g.available, g._legacy = True, True, False
        g._model = SimpleNamespace(extract_entities=lambda t, labels: {
            "entities": {"product_type": ["Electroventilador ", "electroventilador", {"text": "fan"}]}})
        self.assertEqual(g.extract("texto"), ["electroventilador", "fan"])


class FunnelHintsTests(unittest.TestCase):
    def _fake(self, prior, gliner):
        fake = SimpleNamespace(
            cfg={"local_hints": {"enabled": False}},
            rules=SimpleNamespace(valid_pairs=PAIRS, types={"DRILL": {}}),
            taxonomy_profiles={"POWER TOOLS | DRILLS": {}},
            _lh_ready=True, _lh_prior=prior, _lh_gliner=gliner, _lh_k=3,
            _lh_pair_types={"POWER TOOLS | DRILLS": ["DRILL"]},
        )
        fake._local_hints_setup = lambda: None
        fake._types_for_pair_label = lambda label: core.ClefFunnelClassifier._types_for_pair_label(fake, label)
        return fake

    def test_hints_only_valid_known_labels(self):
        prior = SimpleNamespace(top_pairs=lambda b, m, k: [("POWER TOOLS | DRILLS", 1.0), ("OUTDOOR | BLOWERS", 0.5)])
        gl = SimpleNamespace(extract=lambda text: ["electroventilador"])
        out = core.ClefFunnelClassifier._local_hints(self._fake(prior, gl), "Bosch", "GSB", "txt")
        self.assertEqual(out["pairs"], ["POWER TOOLS | DRILLS"])  # BLOWERS fora dos perfis
        self.assertEqual(out["types"], ["DRILL"])
        self.assertEqual(out["phrases"], ["electroventilador"])

    def test_disabled_gives_nothing(self):
        out = core.ClefFunnelClassifier._local_hints(self._fake(None, None), "a", "b", "c")
        self.assertEqual(out, {"pairs": [], "types": [], "phrases": []})


if __name__ == "__main__":
    unittest.main()
