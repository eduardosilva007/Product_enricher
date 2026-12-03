import json
import tempfile
import unittest
from pathlib import Path

import pipeline_produtos as core
from tools import reanalisar_politica_par as tool


class LeituraTests(unittest.TestCase):
    def test_read_records_keeps_only_written_rows(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            p = Path(tmp) / "x.producao.jsonl"
            p.write_text("\n".join(json.dumps(r) for r in [
                {"brand": "A", "model": "1", "written": 1, "final_type": "FAN"},
                {"brand": "B", "model": "2", "written": 0, "final_type": ""},
                {"brand": "C", "model": "3", "written": 1, "final_type": ""},
            ]) + "\n", encoding="utf-8")
            recs = tool.read_records(p)
            self.assertEqual([r["brand"] for r in recs], ["A"])

    def test_read_records_ignores_blank_lines(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            p = Path(tmp) / "y.jsonl"
            p.write_text('\n{"brand":"A","model":"1","written":1,"final_type":"FAN"}\n\n',
                         encoding="utf-8")
            self.assertEqual(len(tool.read_records(p)), 1)


class PoliticaTests(unittest.TestCase):
    REC = {"final_pair": "OTHERS | COOLING FAN"}

    def test_hoje_sempre_usa_o_jev(self):
        self.assertEqual(
            tool.pair_for_policy("hoje", self.REC, "OTHERS | BLOWER FAN", "TAXONOMY_RULE"),
            "OTHERS | COOLING FAN")

    def test_deterministico_sempre_usa_a_regra(self):
        for origin in ("TAXONOMY_RULE", "TYPE_FALLBACK_PAIR", "TAXONOMY_UNMAPPED"):
            self.assertEqual(
                tool.pair_for_policy("deterministico", self.REC, "OTHERS | BLOWER FAN", origin),
                "OTHERS | BLOWER FAN")

    def test_hibrido_usa_regra_so_quando_existe_regra(self):
        for origin in tool.RULE_ORIGINS:
            self.assertEqual(
                tool.pair_for_policy("hibrido", self.REC, "OTHERS | BLOWER FAN", origin),
                "OTHERS | BLOWER FAN")
        for origin in ("TYPE_FALLBACK_PAIR", "TAXONOMY_UNMAPPED"):
            self.assertEqual(
                tool.pair_for_policy("hibrido", self.REC, "OTHERS | BLOWER FAN", origin),
                "OTHERS | COOLING FAN")

    def test_sem_par_deterministico_cai_para_o_jev(self):
        for pol in tool.POLICIES:
            self.assertEqual(tool.pair_for_policy(pol, self.REC, "", "SEM_CACHE"),
                             "OTHERS | COOLING FAN")


class RegrasTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")

    def test_variante_fan_aponta_para_blower_fan(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            novas, changed = tool.rules_with_fan_blower(Path(tmp))
            self.assertGreaterEqual(changed, 1)
            antes = novas.map_taxonomy("FAN", "CORDED", "", "", "")
            self.assertEqual((antes[0], antes[1]), ("OTHERS", "BLOWER FAN"))
            # regras em disco intactas
            atual = self.rules.map_taxonomy("FAN", "CORDED", "", "", "")
            self.assertEqual((atual[0], atual[1]), ("OTHERS", "FAN"))

    def test_escopo_remove_par_de_regra_de_sku_unico(self):
        """PORTABLE WASHER vem de uma regra FANTTIK K100 FLIP; nao vale para todos."""
        amplo = core._taxonomy_pairs_for_type(self.rules, "PRESSURE WASHER")
        restrito = tool.scoped_pairs_for_type(self.rules, "PRESSURE WASHER", "INGCO", "HPWR20018")
        self.assertIn(("OTHERS", "PORTABLE WASHER"), amplo)
        self.assertNotIn(("OTHERS", "PORTABLE WASHER"), restrito)
        self.assertIn(("WASHERS", "WASHER"), restrito)

    def test_escopo_preserva_par_para_o_sku_da_regra(self):
        restrito = tool.scoped_pairs_for_type(self.rules, "PRESSURE WASHER",
                                              "FANTTIK", "K100 FLIP")
        self.assertIn(("OTHERS", "PORTABLE WASHER"), restrito)

    def test_escopo_mantem_regras_sem_brand_ou_model(self):
        """Regras por alias (sem brand/model_regex) continuam valendo para o tipo."""
        amplo = core._taxonomy_pairs_for_type(self.rules, "WATERPUMP")
        restrito = tool.scoped_pairs_for_type(self.rules, "WATERPUMP", "QUALQUER", "XYZ1")
        self.assertTrue(amplo)
        self.assertIn(("OTHERS", "SUBMERSIBLE PUMP"), restrito)


class ResumoTests(unittest.TestCase):
    def _row(self, **kw):
        base = {"variante": "regras atuais", "AUTO": 1, "Tipo certo": 1,
                "Origem regra": "TAXONOMY_RULE", "Par JEV": "P", "Par regra": "P",
                "Par revisado": "P", "ok hoje": 1, "ok hibrido": 1, "ok deterministico": 1}
        base.update(kw)
        return base

    def test_summarize_usa_total_informado_como_base(self):
        rows = [self._row(), self._row(**{"ok hoje": 0})]
        df = tool.summarize(rows, 4)
        r = df.iloc[0]
        self.assertEqual(r["acerto hoje %"], 25.0)
        self.assertEqual(r["acerto hibrido %"], 50.0)
        self.assertEqual(r["AUTO hoje %"], 50.0)

    def test_by_origin_conta_so_tipo_certo(self):
        rows = [self._row(), self._row(**{"Tipo certo": 0, "Par JEV": "X"})]
        df = tool.by_origin(rows, "regras atuais")
        r = df.iloc[0]
        self.assertEqual((r["SKUs"], r["Tipo certo"], r["Par JEV certo"]), (2, 1, 1))


class EscopoDoGateTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")

    def test_detecta_conflito_novo_de_regra_de_sku_unico(self):
        rec = {"brand": "INGCO", "model": "HPWR20018", "final_type": "PRESSURE WASHER",
               "final_pair": "OTHERS | PORTABLE WASHER", "pair": "WASHERS | WASHER",
               "final_ok": 0}
        novos, perdidos = tool.gate_scope_effect([rec], self.rules, None, None)
        self.assertEqual(len(novos), 1)
        self.assertEqual(novos[0]["Modelo"], "HPWR20018")
        self.assertEqual(perdidos, [])

    def test_par_canonico_nao_gera_conflito(self):
        rec = {"brand": "INGCO", "model": "HPWR20018", "final_type": "PRESSURE WASHER",
               "final_pair": "WASHERS | WASHER", "pair": "WASHERS | WASHER", "final_ok": 1}
        novos, _ = tool.gate_scope_effect([rec], self.rules, None, None)
        self.assertEqual(novos, [])

    def test_linha_sem_tipo_ou_par_e_ignorada(self):
        novos, perdidos = tool.gate_scope_effect(
            [{"brand": "A", "model": "1", "final_type": "", "final_pair": "", "pair": "X | Y"}],
            self.rules, None, None)
        self.assertEqual((novos, perdidos), ([], []))
