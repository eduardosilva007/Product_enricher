"""Regras de evidencia presas a um brand/model nao liberam o tipo inteiro.

OTHERS | PORTABLE WASHER existe por causa de uma TAXONOMY_EVIDENCE_RULES do
FANTTIK K100 FLIP. Antes desta correcao o par entrava no conjunto admissivel de
PRESSURE WASHER como um todo, e o gate deixava de enxergar o conflito
TYPE x taxonomia -- a lavadora era gravada com a familia de outro SKU.
"""
import types
import unittest

import pipeline_produtos as core


def _gate_state(identity="STRONG"):
    return types.SimpleNamespace(identity_best=identity)


def _confident_usage():
    return {
        "clef_taxonomy_probability": 0.95, "clef_taxonomy_confidence": 0.9,
        "clef_taxonomy_margin": 0.5, "clef_type_probability": 0.95,
        "clef_type_confidence": 0.9,
    }


class EscopoPorSkuTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")

    def test_sem_sku_mantem_a_visao_ampla(self):
        """Indices globais e pools de candidatos nao podem encolher."""
        for typ in ("PRESSURE WASHER", "WATERPUMP", "LIFT PUMP"):
            self.assertEqual(
                core._taxonomy_pairs_for_type(self.rules, typ),
                core._taxonomy_pairs_for_sku(self.rules, typ),
                typ,
            )

    def test_regra_de_outro_sku_sai_do_conjunto(self):
        amplo = core._taxonomy_pairs_for_type(self.rules, "PRESSURE WASHER")
        restrito = core._taxonomy_pairs_for_sku(
            self.rules, "PRESSURE WASHER", "INGCO", "HPWR20018")
        self.assertIn(("OTHERS", "PORTABLE WASHER"), amplo)
        self.assertNotIn(("OTHERS", "PORTABLE WASHER"), restrito)
        self.assertIn(("WASHERS", "WASHER"), restrito)
        self.assertTrue(restrito.issubset(amplo))

    def test_regra_vale_para_o_proprio_sku(self):
        restrito = core._taxonomy_pairs_for_sku(
            self.rules, "PRESSURE WASHER", "FANTTIK", "K100 FLIP")
        self.assertIn(("OTHERS", "PORTABLE WASHER"), restrito)

    def test_regra_por_alias_continua_valendo_para_qualquer_sku(self):
        """Sem brand/model_regex a regra descreve o tipo, nao um SKU."""
        restrito = core._taxonomy_pairs_for_sku(
            self.rules, "WATERPUMP", "MARCA INEXISTENTE", "ZZ999")
        self.assertIn(("OTHERS", "SUBMERSIBLE PUMP"), restrito)

    def test_taxonomy_rules_e_fallback_nunca_sao_filtrados(self):
        for typ in ("DRILL", "HAMMER DRILL", "FAN"):
            restrito = core._taxonomy_pairs_for_sku(self.rules, typ, "X", "Y1")
            canonico = self.rules.map_taxonomy(typ, "CORDED", "", "X", "Y1")
            self.assertIn((canonico[0], canonico[1]), restrito, typ)


class GateComEscopoTests(unittest.TestCase):
    """O gate passa a enxergar o conflito que o escopo amplo escondia."""

    def setUp(self):
        self.rules = core.Rules(core.ROOT / "regras_negocio.json")
        self.data = {
            "decision": "RESOLVED", "product_type": "PRESSURE WASHER",
            "power": "CORDED", "category_general": "OTHERS",
            "family": "PORTABLE WASHER",
        }

    def test_conflito_detectado_para_sku_de_outra_marca(self):
        ok, reason = core._clef_auto_gate(
            self.data, _confident_usage(), self.rules, _gate_state(),
            {}, "INGCO", "HPWR20018")
        self.assertFalse(ok)
        self.assertEqual(reason, "CLEF_TYPE_TAXONOMY_CONFLICT")

    def test_sku_dono_da_regra_nao_vira_conflito(self):
        ok, reason = core._clef_auto_gate(
            self.data, _confident_usage(), self.rules, _gate_state(),
            {}, "FANTTIK", "K100 FLIP")
        self.assertTrue(ok, reason)

    def test_par_canonico_segue_aprovado(self):
        data = dict(self.data, category_general="WASHERS", family="WASHER")
        ok, reason = core._clef_auto_gate(
            data, _confident_usage(), self.rules, _gate_state(),
            {}, "INGCO", "HPWR20018")
        self.assertTrue(ok, reason)

    def test_kill_switch_restaura_o_comportamento_antigo(self):
        cfg = {"clef": {"auto_approval": {"scope_evidence_rules_to_sku": False}}}
        ok, _ = core._clef_auto_gate(
            self.data, _confident_usage(), self.rules, _gate_state(),
            cfg, "INGCO", "HPWR20018")
        self.assertTrue(ok)

    def test_sem_sku_informado_nao_muda_nada(self):
        """Chamadas legadas (sem brand/model) mantem o comportamento anterior."""
        ok, _ = core._clef_auto_gate(
            self.data, _confident_usage(), self.rules, _gate_state(), {})
        self.assertTrue(ok)

    def test_poder_desconhecido_continua_tendo_precedencia(self):
        data = dict(self.data, power="UNKNOWN")
        ok, reason = core._clef_auto_gate(
            data, _confident_usage(), self.rules, _gate_state(),
            {}, "INGCO", "HPWR20018")
        self.assertFalse(ok)
        self.assertEqual(reason, "CLEF_POWER_UNVERIFIED")


class ConfigTests(unittest.TestCase):
    def test_flag_padrao_ligada(self):
        self.assertTrue(core._sku_scoped_pairs_enabled({}))
        self.assertTrue(core._sku_scoped_pairs_enabled({"clef": {}}))

    def test_flag_desligavel(self):
        self.assertFalse(core._sku_scoped_pairs_enabled(
            {"clef": {"auto_approval": {"scope_evidence_rules_to_sku": False}}}))

    def test_pipeline_config_declara_a_flag_ligada(self):
        cfg = core.read_json(core.ROOT / "pipeline_config.json")
        self.assertIs(
            cfg["clef"]["auto_approval"]["scope_evidence_rules_to_sku"], True)
