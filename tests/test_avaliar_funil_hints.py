import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import pipeline_produtos as core
from tools import avaliar_funil_hints as tool


class AvaliarFunilHintsTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")

    def test_group_key_series_and_numeric(self):
        self.assertEqual(tool.group_key("Czerweny", "3SHF1100"), tool.group_key("Czerweny", "3SHF1500"))
        self.assertEqual(tool.group_key("CTP", "2147568"), tool.group_key("CTP", "2147999"))
        self.assertNotEqual(tool.group_key("CTP", "2147568"), tool.group_key("CTP", "9999999"))

    def test_phrase_hits_type_uses_whole_word_alias(self):
        typ = next(iter(self.rules.types))
        self.assertTrue(tool.phrase_hits_type(self.rules, [typ.lower()], typ))
        self.assertFalse(tool.phrase_hits_type(self.rules, ["nada a ver"], typ))
        self.assertFalse(tool.phrase_hits_type(self.rules, [], typ))

    def test_memo_gliner_caches_and_counts(self):
        calls = []
        inner = SimpleNamespace(extract=lambda t: calls.append(t) or ["x"], available=True, reason="")
        g = tool.MemoGliner(inner)
        self.assertEqual(g.extract("a"), ["x"])
        self.assertEqual(g.extract("a"), ["x"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(g.calls, 1)

    def test_run_arm_toggles_hints_and_reranker(self):
        seen = {}

        class FakeFunnel:
            _lh_k = 3

            def _semantic_candidates(self, brand, model, s1):
                seen[len(seen)] = (self._lh_prior is not None, self._lh_gliner is not None, self.rerank_taxonomy)
                return {"type_candidates": ["A"], "taxonomy_candidates": ["P"], "local_hints": {}}

        f, prior, gl = FakeFunnel(), object(), object()
        for arm in tool.ARMS:
            tool.run_arm(f, arm, prior, gl, "b", "m", None)
        self.assertEqual(list(seen.values()), [
            (False, False, True), (False, True, True), (True, False, True),
            (True, True, True), (True, True, False)])

    def test_filtered_prior_excludes_tested_groups(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            pair = sorted(p for p in self.rules.valid_pairs if p[0] != "OTHERS")[:2]
            rows = [("Acme", f"AB{i}", *pair[0]) for i in range(4)] + [("Zed", f"ZQ{i}", *pair[1]) for i in range(4)]
            gold = Path(tmp) / "g.xlsx"
            pd.DataFrame(rows, columns=["Marca", "Modelo", "Category General", "FAMILY"]).to_excel(gold, index=False)
            groups = {tool.group_key("Acme", "AB9")}
            prior, total, kept = tool.build_filtered_prior(str(gold), self.rules, groups, Path(tmp))
            self.assertEqual((total, kept), (8, 4))

    def test_summarize_rates(self):
        arms = {a: {"type_hit": 1, "pair_hit": 0, "n_type": 6, "n_pair": 6, "seconds": 1.0} for a in tool.ARMS}
        df = tool.summarize([{"arms": arms}, {"arms": {**arms, "base": {**arms["base"], "type_hit": 0}}}], 2)
        base = df[df["Braco"] == "base"].iloc[0]
        self.assertEqual(base["Tipo nos candidatos %"], 50.0)
        self.assertEqual(base["Par nos candidatos %"], 0.0)

class JevModeTests(unittest.TestCase):
    ITEM = {"brand": "B", "model": "M1", "type": "FAN", "pair": "OTHERS | FAN"}

    def test_arm_record_flags_wrong_resolved_and_other(self):
        ok = tool.jev_arm_record(self.ITEM, {"decision": "RESOLVED", "product_type": "FAN",
                                             "taxonomy_pair": "OTHERS | FAN"}, {"total_tokens": 10}, 1.0)
        self.assertEqual((ok["both_ok"], ok["wrong_resolved"], ok["resolved"]), (1, 0, 1))
        bad = tool.jev_arm_record(self.ITEM, {"decision": "RESOLVED", "product_type": "FAN",
                                              "taxonomy_pair": "OTHERS | BLOWER FAN"}, {}, 1.0)
        self.assertEqual((bad["both_ok"], bad["wrong_resolved"]), (0, 1))
        oth = tool.jev_arm_record(self.ITEM, {"decision": "INSUFFICIENT_EVIDENCE", "product_type": "REVISAR",
                                              "taxonomy_pair": "OTHERS | FAN"}, {}, 1.0)
        self.assertEqual((oth["other_or_insufficient"], oth["resolved"], oth["wrong_resolved"]), (1, 0, 0))

    def _chosen(self, n):
        raw = SimpleNamespace(raw_hash="h")
        return [({"brand": "B", "model": f"M{i}", "type": "FAN", "pair": "OTHERS | FAN"}, None, raw)
                for i in range(1, n + 1)]

    def _fake(self, correct_when_rr):
        calls = []

        class F:
            api_calls = 0
            max_calls_per_run = 0
            db = None
            rerank_taxonomy = True

            def preflight(self):
                return {}

            def classify(self, key, raw_hash, brand, model, s1):
                if self.max_calls_per_run and F.api_calls >= self.max_calls_per_run:
                    raise core.OperationalPause("CLEF_RUN_CAP", "cap")
                F.api_calls += 1
                calls.append(self.rerank_taxonomy)
                good = self.rerank_taxonomy == correct_when_rr
                data = {"decision": "RESOLVED", "product_type": "FAN",
                        "taxonomy_pair": "OTHERS | FAN" if good else "OTHERS | X"}
                return data, False, {"semantic_taxonomy_candidates": ["OTHERS | FAN"], "total_tokens": 5}

        return F(), calls

    def test_run_jev_both_arms_alternate_and_cap(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            out = Path(tmp) / "o.xlsx"
            args = SimpleNamespace(out=str(out), resume=False, jev_max_calls=5)
            funnel, calls = self._fake(correct_when_rr=True)
            recs = tool.run_jev(funnel, self._chosen(4), args, Path(tmp))
            # cap de 5 chamadas: SKU 1 (2) + SKU 2 (2) completos; SKU 3 para na 5a chamada
            self.assertEqual(len(recs), 2)
            self.assertEqual(calls[:4], [True, False, False, True])  # ordem alternada
            summ = tool.summarize_jev(recs)
            base = summ[summ["Braco"] == "jev_base"].iloc[0]
            semrr = summ[summ["Braco"] == "jev_sem_rr"].iloc[0]
            self.assertEqual(base["Tipo+par certos %"], 100.0)
            self.assertEqual(semrr["Tipo+par certos %"], 0.0)
            self.assertEqual(semrr["Fecha errado % (falso positivo)"], 100.0)

    def test_run_jev_resume_skips_done(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            out = Path(tmp) / "o.xlsx"
            funnel, calls = self._fake(correct_when_rr=True)
            args = SimpleNamespace(out=str(out), resume=False, jev_max_calls=100)
            tool.run_jev(funnel, self._chosen(2), args, Path(tmp))
            first = len(calls)
            funnel2, calls2 = self._fake(correct_when_rr=True)
            args2 = SimpleNamespace(out=str(out), resume=True, jev_max_calls=100)
            (Path(tmp) / "novo").mkdir()
            recs = tool.run_jev(funnel2, self._chosen(3), args2, Path(tmp) / "novo")
            self.assertEqual(len(recs), 3)
            self.assertEqual(len(calls2), 2)   # so o SKU novo (2 bracos)
            self.assertEqual(first, 4)


if __name__ == "__main__":
    unittest.main()
