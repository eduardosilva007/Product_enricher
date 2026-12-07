"""A Base de Produtos pode repetir o MESMO par; a Base Final espelha todas.

Em 07/12/2026 a promocao de 1000 SKUs abortou com
CENTRALIZE_INVALID_EXACT_IDENTITY:evolabs|reverseairflow. A Base de Produtos
tem duas linhas identicas desse par (grafia igual na origem) e a Base Final
reflete as duas -- de proposito, porque todo item precisa aparecer para o
PROCV. A promocao usava apenas matches[0] e recusava o resto.

Regra validada aqui: uma proposta vale para TODAS as linhas daquele par, e a
protecao (Revisao B.I, baseline aceita, Status manual) e avaliada linha por
linha, nunca em bloco. Nenhuma linha e criada nem removida.
"""
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pipeline_produtos as core

RULES = SimpleNamespace(version="test", hash="hash")


def _row(marca, modelo, **kw):
    base = {"Marca": marca, "Modelo": modelo, "O que é (Tipo)": "",
            "Alimentação": "", "Category General": "", "FAMILY": "",
            "Título Real": "", "Próxima Ação": "", "Status": "Script",
            "Revisão": "REVISAR", "Revisão B.I": ""}
    base.update(kw)
    return base


class DuplicateRowPromotionTests(unittest.TestCase):
    def _baselines(self, folder, rows):
        originals, staged = {}, {}
        for name in ("master", "final"):
            path = Path(folder) / (name + ".xlsx")
            pd.DataFrame(rows).to_excel(
                path, sheet_name="Consolidado" if name == "master" else "Base Final",
                index=False)
            stage = Path(folder) / ("stage_" + name + ".xlsx")
            shutil.copy2(path, stage)
            originals[name] = {"path": str(path)}
            staged[name] = stage
        return originals, staged

    def _promote(self, folder, rows):
        originals, staged = self._baselines(folder, rows)
        pairs = {"evolabs|reverseairflow": ("EVOLABS", "REVERSE AIRFLOW")}
        raw = [("EVOLABS", "REVERSE AIRFLOW",
                {"results": [{"title": "Evolabs reverse airflow fan", "url": "http://x"}],
                 "_collection": {"state": "OK", "curated_results": [
                     {"title": "Evolabs reverse airflow fan", "url": "http://x"}]}})]
        records = [{"Marca": "EVOLABS", "Modelo": "REVERSE AIRFLOW",
                    "O que é (Tipo)": "FAN", "Category General": "OTHERS",
                    "FAMILY": "BLOWER FAN", "Resolution State": "RESOLVED",
                    "Auto Eligible": "SIM", "Review Required": "NÃO",
                    "Classification Identity": "STRONG"}]
        result = core._night_stage_output_only_canonical(
            originals, staged, pairs, raw, records, RULES)
        after, _ = core._read_business_sheet(staged["final"])
        return result, after, originals, staged

    def test_duas_linhas_identicas_sao_ambas_atualizadas(self):
        rows = [_row("ACME", "A1"),
                _row("EVOLABS", "REVERSE AIRFLOW"),
                _row("OUTRO", "B2"),
                _row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result, after, _, _ = self._promote(tmp, rows)
            alvo = after.loc[(after["Marca"] == "EVOLABS")
                             & (after["Modelo"] == "REVERSE AIRFLOW")]
            self.assertEqual(len(after), 4, "nenhuma linha pode ser criada ou removida")
            self.assertEqual(len(alvo), 2, "as duas linhas do par continuam na base")
            for _, linha in alvo.iterrows():
                self.assertEqual(linha["O que é (Tipo)"], "FAN")
                self.assertEqual(linha["FAMILY"], "BLOWER FAN")
            self.assertEqual(result["cohort"], 1)
            self.assertEqual(result["classification_rows"], 1)

    def test_rendimento_conta_por_SKU_e_nao_por_linha(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW"), _row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result, _, _, _ = self._promote(tmp, rows)
            self.assertEqual(result["yield"]["classified"], 1,
                             "duas linhas do mesmo SKU nao sao dois SKUs classificados")
            self.assertEqual(sum(result["yield"].values()), result["cohort"])

    def test_linha_travada_por_BI_nao_e_tocada_e_a_outra_sim(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW", **{"Revisão B.I": "OK",
                                                      "FAMILY": "ESCOLHA HUMANA",
                                                      "Revisão": "VALIDADO_MANUAL"}),
                _row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _, after, _, _ = self._promote(tmp, rows)
            self.assertEqual(after.iloc[0]["FAMILY"], "ESCOLHA HUMANA")
            self.assertEqual(after.iloc[0]["Revisão B.I"], "OK")
            self.assertEqual(after.iloc[1]["FAMILY"], "BLOWER FAN")

    def test_todas_as_linhas_travadas_nada_muda(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW", **{"Revisão B.I": "OK",
                                                      "FAMILY": "H1"}),
                _row("EVOLABS", "REVERSE AIRFLOW", **{"Revisão B.I": "OK",
                                                      "FAMILY": "H2"})]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            result, after, originals, staged = self._promote(tmp, rows)
            self.assertEqual(list(after["FAMILY"]), ["H1", "H2"])
            self.assertEqual(result["yield"]["protected_unchanged"], 1)

    def test_status_manual_tambem_protege_linha_isolada(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW", Status="Manual", FAMILY="MANUAL"),
                _row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _, after, _, _ = self._promote(tmp, rows)
            self.assertEqual(after.iloc[0]["FAMILY"], "MANUAL")
            self.assertEqual(after.iloc[1]["FAMILY"], "BLOWER FAN")

    def test_tres_linhas_do_mesmo_par(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW") for _ in range(3)]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _, after, _, _ = self._promote(tmp, rows)
            self.assertEqual(len(after), 3)
            self.assertEqual(set(after["FAMILY"]), {"BLOWER FAN"})

    def test_chave_divergente_do_par_continua_sendo_recusada(self):
        """So a duplicata exata foi liberada; identidade incoerente ainda aborta.

        Aqui a recusa vem de CENTRALIZE_RAW_KEYS_DIFFER, uma validacao anterior:
        o importante e que a coorte nao entre com chave que nao corresponde ao
        par, nunca qual das barreiras dispara primeiro.
        """
        rows = [_row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            originals, staged = self._baselines(tmp, rows)
            pairs = {"chave|errada": ("EVOLABS", "REVERSE AIRFLOW")}
            raw = [("EVOLABS", "REVERSE AIRFLOW", {"results": [], "_collection": {}})]
            with self.assertRaises(RuntimeError) as ctx:
                core._night_stage_output_only_canonical(
                    originals, staged, pairs, raw, [], RULES)
            self.assertTrue(str(ctx.exception).startswith("CENTRALIZE_"),
                            str(ctx.exception))

    def test_a_barreira_de_identidade_segue_no_codigo(self):
        """Removi apenas a parte 'len(matches) > 1'; a checagem de chave fica."""
        import inspect
        src = inspect.getsource(core._night_stage_output_only_canonical)
        self.assertIn('raise RuntimeError("CENTRALIZE_INVALID_EXACT_IDENTITY:" + key)', src)
        self.assertIn("if key != business_key(*pair):", src)
        self.assertNotIn("len(exact.get(pair, [])) > 1", src)
        self.assertIn("CENTRALIZE_NORMALIZED_ALIAS_COLLISION", src)

    def test_consolidado_permanece_intacto(self):
        rows = [_row("EVOLABS", "REVERSE AIRFLOW"), _row("EVOLABS", "REVERSE AIRFLOW")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _, _, originals, staged = self._promote(tmp, rows)
            self.assertEqual(core.file_hash(staged["master"]),
                             core.file_hash(Path(originals["master"]["path"])))

    def test_sku_novo_duplicado_na_coorte_nao_duplica_na_final(self):
        """SKU ausente da Final entra UMA vez, mesmo com proposta unica."""
        rows = [_row("ACME", "A1")]
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            _, after, _, _ = self._promote(tmp, rows)
            alvo = after.loc[(after["Marca"] == "EVOLABS")
                             & (after["Modelo"] == "REVERSE AIRFLOW")]
            self.assertEqual(len(alvo), 1)
            self.assertEqual(alvo.iloc[0]["FAMILY"], "BLOWER FAN")
            self.assertEqual(core.safe(alvo.iloc[0]["Revisão B.I"]), "")
