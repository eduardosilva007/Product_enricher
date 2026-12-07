"""Uma gravacao de metadado nunca pode descartar trabalho pago.

Em 04/12/2026 uma campanha de 1000 SKUs concluiu coleta e classificacao (2h18
de Search e JEV pagos) e morreu com WinError 5 ao gravar o run_report.json: o
``os.replace`` do atomic_json nao tinha nenhuma repeticao. A campanha ficou
BLOCKED, a promocao (que so olha COMPLETE) nao a enxergava, e o menu nao a
oferecia para retomada. Estes testes cobrem as tres pontas.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pipeline_produtos as core


class AtomicJsonRetryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = Path(self._tmp.name) / "run_report.json"
        self.addCleanup(self._tmp.cleanup)

    def test_grava_normalmente_sem_bloqueio(self):
        core.atomic_json(self.path, {"a": 1})
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"a": 1})

    def test_repete_apos_acesso_negado_transitorio(self):
        real = Path.replace
        calls = {"n": 0}

        def flaky(self_path, target):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError(5, "Acesso negado")
            return real(self_path, target)

        with mock.patch.object(Path, "replace", flaky), \
                mock.patch.object(core.time, "sleep") as slept:
            core.atomic_json(self.path, {"ok": True})
        self.assertEqual(calls["n"], 3)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual(slept.call_count, 2, "deve esperar entre as tentativas")

    def test_espera_cresce_entre_tentativas(self):
        with mock.patch.object(Path, "replace",
                               side_effect=PermissionError(5, "Acesso negado")), \
                mock.patch.object(core.time, "sleep") as slept:
            with self.assertRaises(OSError):
                core.atomic_json(self.path, {"x": 1})
        delays = [c.args[0] for c in slept.call_args_list]
        self.assertEqual(len(delays), core.ATOMIC_REPLACE_ATTEMPTS - 1)
        self.assertEqual(delays, sorted(delays))
        self.assertLess(delays[0], delays[-1])

    def test_desiste_depois_do_limite_e_identifica_o_arquivo(self):
        with mock.patch.object(Path, "replace",
                               side_effect=PermissionError(5, "Acesso negado")), \
                mock.patch.object(core.time, "sleep"):
            with self.assertRaises(OSError) as ctx:
                core.atomic_json(self.path, {"x": 1})
        self.assertIn("ATOMIC_JSON_REPLACE_FAILED", str(ctx.exception))
        self.assertIn("run_report.json", str(ctx.exception))

    def test_numero_de_tentativas_e_suficiente_para_antivirus(self):
        self.assertGreaterEqual(core.ATOMIC_REPLACE_ATTEMPTS, 3)
        total = sum(core.ATOMIC_REPLACE_BACKOFF * (2 ** i)
                    for i in range(core.ATOMIC_REPLACE_ATTEMPTS - 1))
        self.assertGreaterEqual(total, 1.0, "janela de repeticao curta demais")
        self.assertLessEqual(total, 30.0, "nao pode travar a campanha esperando")


class ReportWriteIsNotFatalTests(unittest.TestCase):
    """O bloco final de overnight_run_one nao pode propagar erro de gravacao."""

    def test_finally_registra_e_segue(self):
        import inspect
        src = inspect.getsource(core.overnight_run_one)
        tail = src[src.index('state["mass_approval"]="BLOCKED_PENDING'):]
        self.assertIn("try:", tail)
        self.assertIn('atomic_json(run/"run_report.json",state)', tail)
        self.assertIn("except OSError as exc:", tail)
        self.assertIn("RUN REPORT NAO GRAVADO", tail)
        self.assertNotIn("raise", tail)


class BlockedCampaignIsResumableTests(unittest.TestCase):
    """Campanha BLOCKED cujo sublote concluiu as etapas tem de ser oferecida."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self._out = core.OUT
        core.OUT = self.root
        self.addCleanup(setattr, core, "OUT", self._out)
        self.addCleanup(self._tmp.cleanup)

    def _campaign(self, status, stages, promotion=None):
        run = self.root / "20261204T111756Z_281e1d3d"
        run.mkdir(parents=True, exist_ok=True)
        (run / "run_report.json").write_text(json.dumps({"stages": stages}), encoding="utf-8")
        folder = self.root / "campaigns" / "20261204T111513Z_a23445c1"
        folder.mkdir(parents=True, exist_ok=True)
        state = {"status": status, "night_output_only": True, "tavily_pool": True,
                 "active_run": str(run), "limits": {"target": 1000}}
        if promotion:
            state["promotion"] = promotion
        (folder / "campaign.json").write_text(json.dumps(state), encoding="utf-8")
        return folder

    def test_blocked_com_etapas_pass_e_oferecida(self):
        self._campaign("BLOCKED", {"collection": {"status": "PASS"},
                                   "classification": {"status": "PASS"}})
        found = core._night_incomplete_campaigns()
        self.assertEqual(len(found), 1, "sem isso a campanha fica presa e nao promove")

    def test_blocked_com_classificacao_falha_tambem_e_oferecida(self):
        """Coleta paga concluida: retomar e a unica via de chegar a COMPLETE.

        A classificacao pode ser retomada (JEV custa centavos), entao travar a
        campanha aqui so impediria a promocao do que ja foi pago.
        """
        self._campaign("BLOCKED", {"collection": {"status": "PASS"},
                                   "classification": {"status": "FAIL", "attempts": 1,
                                                      "exit_code": 2}})
        self.assertEqual(len(core._night_incomplete_campaigns()), 1)

    def test_blocked_sem_coleta_nao_e_oferecida(self):
        self._campaign("BLOCKED", {"collection": {"status": "FAIL"}})
        self.assertEqual(core._night_incomplete_campaigns(), [])

    def test_running_continua_sendo_oferecida(self):
        self._campaign("RUNNING", {})
        self.assertEqual(len(core._night_incomplete_campaigns()), 1)

    def test_campanha_ja_promovida_nao_volta(self):
        self._campaign("BLOCKED", {"collection": {"status": "PASS"},
                                   "classification": {"status": "PASS"}},
                       promotion={"status": "COMMITTED"})
        self.assertEqual(core._night_incomplete_campaigns(), [])

    def test_relatorio_ilegivel_nao_e_oferecido(self):
        folder = self._campaign("BLOCKED", {"collection": {"status": "PASS"},
                                            "classification": {"status": "PASS"}})
        state = json.loads((folder / "campaign.json").read_text(encoding="utf-8"))
        Path(state["active_run"], "run_report.json").write_text("{quebrado",
                                                                encoding="utf-8")
        self.assertEqual(core._night_incomplete_campaigns(), [])


class StageProgressTests(unittest.TestCase):
    """O operador nao pode ficar horas sem saber se a etapa avanca."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.log = Path(self._tmp.name) / "collection_01.log"
        self.addCleanup(self._tmp.cleanup)

    def test_pega_a_ultima_linha_com_progresso(self):
        self.log.write_text(
            "08:57:38 [INFO] ROUTER | produto=611/1000 provider=tavily\n"
            "08:57:42 [INFO] COLETA 611/1000 | EBARA 3D | requests=1\n"
            "08:57:46 [INFO] ROUTER | produto=612/1000 provider=tavily\n",
            encoding="utf-8")
        self.assertIn("612/1000", core._stage_progress_line(self.log))

    def test_sem_progresso_devolve_vazio(self):
        self.log.write_text("carregando modelo\npronto\n", encoding="utf-8")
        self.assertEqual(core._stage_progress_line(self.log), "")

    def test_log_ausente_nao_levanta(self):
        self.assertEqual(core._stage_progress_line(self.log / "nao_existe"), "")

    def test_le_apenas_o_fim_do_arquivo(self):
        self.log.write_text("x" * 100000 + "\n[INFO] COLETA 999/1000 | FIM\n",
                            encoding="utf-8")
        self.assertIn("999/1000", core._stage_progress_line(self.log))

    def test_linha_repetida_conta_como_silencio(self):
        self.log.write_text("[INFO] COLETA 5/10 | X\n", encoding="utf-8")
        line, idle = core._print_stage_progress(self.log, "collection", "", 0)
        self.assertIn("5/10", line)
        self.assertEqual(idle, 0)
        same, idle = core._print_stage_progress(self.log, "collection", line, 0)
        self.assertEqual((same, idle), (line, 1))

    def test_silencio_longo_avisa_e_zera(self):
        self.log.write_text("[INFO] COLETA 5/10 | X\n", encoding="utf-8")
        _, idle = core._print_stage_progress(self.log, "collection",
                                             "[INFO] COLETA 5/10 | X",
                                             core.STAGE_IDLE_BEATS - 1)
        self.assertEqual(idle, 0)

    def test_run_stage_preserva_o_prazo_total(self):
        """A espera em fatias nao pode esticar nem encurtar o timeout."""
        import inspect
        src = inspect.getsource(core.run_stage)
        self.assertIn("deadline=time.monotonic()+timeout*60", src)
        self.assertIn("proc.kill();proc.wait()", src)
        self.assertIn('item["status"]="TIMEOUT"', src)
        self.assertIn("min(STAGE_PROGRESS_SECONDS,left)", src)
        self.assertIn('PYTHONUNBUFFERED="1"', inspect.getsource(core.run_stage))


class PerfVisibilityTests(unittest.TestCase):
    """Nenhum bloco de minutos pode ficar sem linha de log."""

    def test_digest_registra_arquivos_grandes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            big = Path(tmp) / "cache.sqlite"
            with big.open("wb") as fh:
                fh.truncate(core.DIGEST_PERF_MIN_BYTES + 1)
            with self.assertLogs(core.LOG, level="INFO") as logs:
                core.digest(big)
            self.assertTrue(any("PERF | digest" in m for m in logs.output))

    def test_digest_nao_polui_com_arquivos_pequenos(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            small = Path(tmp) / "x.json"
            small.write_text("{}", encoding="utf-8")
            with mock.patch.object(core.LOG, "info") as info:
                core.digest(small)
            self.assertFalse(info.called)

    def test_protected_originals_mede_o_tempo(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src = Path(tmp) / "final.xlsx"
            src.write_text("conteudo", encoding="utf-8")
            originals = Path(tmp) / "original_sources.json"
            originals.write_text(json.dumps(
                {"final": {"path": str(src), "sha256": core.digest(src)}}), encoding="utf-8")
            with self.assertLogs(core.LOG, level="INFO") as logs:
                altered = core.protected_originals({"originals": str(originals)})
            self.assertEqual(altered, [])
            self.assertTrue(any("PERF | protected_originals" in m for m in logs.output))

    def test_protected_originals_detecta_alteracao(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src = Path(tmp) / "final.xlsx"
            src.write_text("antes", encoding="utf-8")
            originals = Path(tmp) / "original_sources.json"
            originals.write_text(json.dumps(
                {"final": {"path": str(src), "sha256": core.digest(src)}}), encoding="utf-8")
            src.write_text("depois", encoding="utf-8")
            self.assertEqual(core.protected_originals({"originals": str(originals)}),
                             ["final"])

    def test_verificacao_central_avisa_antes_de_demorar(self):
        import inspect
        src = inspect.getsource(core._prepare_central_state)
        self.assertIn("VERIFICACAO CENTRAL", src)
        self.assertIn("PERF | audit_committed_classifications", src)


class CrashedClassificationResumeTests(unittest.TestCase):
    """Worker morto no aquecimento: retomar so quando NENHUMA chamada foi gravada.

    Em 04/12/2026 o notebook desligou durante o carregamento do BGE, depois da
    coleta de 1000 SKUs ja paga. A etapa ficou em RUNNING, sem exit_code e sem
    a chave "log" (o relatorio e gravado antes do subprocesso iniciar), e a
    retomada era recusada -- deixando a coleta paga sem como ser promovida.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.run = Path(self._tmp.name)
        self.db = self.run / "source_classification_db.sqlite"
        self.isolated = {"files": {"classification_db": str(self.db)}}
        self.started = "2026-12-04T18:54:44.076930+00:00"
        self.addCleanup(self._tmp.cleanup)

    def _llm_cache(self, moments):
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS llm_cache (
                cache_id TEXT PRIMARY KEY, created_at TEXT NOT NULL)""")
            conn.executemany("INSERT INTO llm_cache VALUES (?,?)",
                             [(f"c{i}", m) for i, m in enumerate(moments)])
            conn.commit()

    def _stage(self, **kw):
        base = {"attempts": 1, "status": "RUNNING", "started_at": self.started}
        base.update(kw)
        return base

    def test_retoma_quando_nada_foi_gravado(self):
        self._llm_cache(["2026-12-01T10:00:00-03:00"])      # de execucao anterior
        self.assertTrue(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_nao_retoma_com_resposta_gravada_na_etapa(self):
        """Fuso local no cache x UTC no started_at: comparar como datetime."""
        self._llm_cache(["2026-12-04T16:30:00-03:00"])      # = 19:30Z, depois do inicio
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_nao_retoma_se_o_log_mostra_progresso(self):
        self._llm_cache([])
        (self.run / "classification_01.log").write_text(
            "[INFO] PROGRESSO | 12/443\n", encoding="utf-8")
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_log_sem_progresso_nao_impede(self):
        self._llm_cache([])
        (self.run / "classification_01.log").write_text(
            "[INFO] LLM BUDGET | provider=jev | http_cap=1500\n"
            "[INFO] LLM PRE-FLIGHT OK | provider=jev\n"
            "[INFO] SEMANTIC FUNNEL loading\n", encoding="utf-8")
        self.assertTrue(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_segunda_tentativa_nunca_e_liberada(self):
        self._llm_cache([])
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(attempts=2), self.isolated))

    def test_falha_com_exit_code_nao_entra_por_aqui(self):
        """FAIL tem o seu proprio criterio (_classification_failed_before_llm)."""
        self._llm_cache([])
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(status="FAIL", exit_code=1), self.isolated))

    def test_timeout_tambem_vale(self):
        self._llm_cache([])
        self.assertTrue(core._classification_crashed_without_llm_calls(
            self.run, self._stage(status="TIMEOUT", log="classification_01.log"),
            self.isolated))

    def test_banco_ausente_falha_fechada(self):
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_tabela_ausente_falha_fechada(self):
        import sqlite3
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE outra (x INTEGER)")
            conn.commit()
        self.assertIsNone(core._persisted_llm_calls_since(self.db, self.started))
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_data_ilegivel_falha_fechada(self):
        self._llm_cache(["nao-e-data"])
        self.assertIsNone(core._persisted_llm_calls_since(self.db, self.started))
        self.assertFalse(core._classification_crashed_without_llm_calls(
            self.run, self._stage(), self.isolated))

    def test_inicio_ilegivel_falha_fechada(self):
        self._llm_cache([])
        self.assertIsNone(core._persisted_llm_calls_since(self.db, "sem-data"))

    def test_conta_apenas_respostas_da_etapa(self):
        self._llm_cache(["2026-12-01T10:00:00-03:00", "2026-12-04T17:00:00-03:00",
                         "2026-12-04T16:30:00-03:00"])
        self.assertEqual(core._persisted_llm_calls_since(self.db, self.started), 2)

    def test_banco_somente_leitura_nao_e_alterado(self):
        self._llm_cache(["2026-12-01T10:00:00-03:00"])
        antes = self.db.stat().st_mtime_ns
        core._persisted_llm_calls_since(self.db, self.started)
        self.assertEqual(self.db.stat().st_mtime_ns, antes)

    def test_fluxo_de_retomada_reseta_a_etapa_e_preserva_o_log(self):
        import inspect
        src = inspect.getsource(core.overnight_run_one)
        self.assertIn("_classification_crashed_without_llm_calls", src)
        self.assertIn('reason = "failed_before_llm"', src)
        self.assertIn('reason = "crashed_without_llm"', src)
        self.assertIn('reason = "resumed_with_spend"', src)
        self.assertIn('stages["classification"] = {"attempts": 0}', src)
        self.assertIn('classification_01.{reason}_{done + 1}.log', src)
        self.assertIn("MAX_CLASSIFICATION_RESUMES", src)


class ResumeWithSpendTests(unittest.TestCase):
    """Retomada apos gasto JEV: barata, limitada contra laco, auditada.

    JEV custa US$ 0,042 por milhao de tokens de entrada, com saida gratuita. Um
    lote de 1000 SKUs medido consumiu ~600 mil tokens, ou cerca de tres
    centavos. Travar o sublote para proteger esse valor custou uma manha de
    recuperacao manual em 07/12/2026 -- por isso a retomada e permitida e o
    unico teto que resta existe contra laco infinito.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name) / "controlled_night"
        self.run = self.root / "interrompido"
        self.run.mkdir(parents=True)
        (self.run / "original_sources.json").write_text("{}", encoding="utf-8")
        (self.run / "isolated_config.json").write_text(json.dumps({"files": {
            "input": str(self.run / "cohort.xlsx"), "cache": str(self.run / "c.sqlite"),
            "master": str(self.run / "m.xlsx"), "final": str(self.run / "f.xlsx"),
            "classification_db": str(self.run / "db.sqlite"),
            "output": str(self.run / "out.xlsx"),
            "inventory_output": str(self.run / "inv.xlsx")}}), encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def _report(self, stages):
        (self.run / "run_report.json").write_text(json.dumps({
            "budget": {"search": 5, "jev_calls": 15, "tokens": 30000},
            "cohort_count": 5, "prior_serper_quota_error_rescue_authorized": True,
            "originals": str(self.run / "original_sources.json"),
            "stages": stages}), encoding="utf-8")

    def _args(self):
        from types import SimpleNamespace
        return SimpleNamespace(execute_live=True, resume_dir=str(self.run),
                               search_budget=5, llm_budget=15, token_budget=30000,
                               timeout_minutes=120,
                               allow_prior_serper_quota_error=True)

    def _run_once(self):
        from unittest.mock import patch
        with patch.object(core, "OUT", self.root), patch.object(core, "gate"), \
                patch.object(core, "protected_originals", return_value=[]), \
                patch.object(core, "outcome_audit", return_value=True), \
                patch.object(core, "run_stage", return_value=True) as run_stage:
            rc = core.overnight_run_one(self._args(), {})
        etapas = [c.args[2] for c in run_stage.call_args_list]
        report = json.loads((self.run / "run_report.json").read_text(encoding="utf-8"))
        return rc, etapas, report

    def test_retomada_com_gasto_reexecuta_apenas_a_classificacao(self):
        self._report({"collection": {"status": "PASS", "attempts": 1},
                      "classification": {"status": "TIMEOUT", "attempts": 1,
                                         "log": "classification_01.log",
                                         "started_at": "2026-12-04T19:45:36+00:00"}})
        rc, etapas, report = self._run_once()
        self.assertEqual(rc, 0)
        self.assertEqual(etapas, ["classification"])
        self.assertIn("classification_resumed_with_spend_1", report["stages"])
        self.assertEqual(report["stages"]["collection"]["attempts"], 1)

    def test_tentativa_anterior_fica_registrada_para_auditoria(self):
        self._report({"collection": {"status": "PASS", "attempts": 1},
                      "classification": {"status": "TIMEOUT", "attempts": 1,
                                         "log": "classification_01.log",
                                         "started_at": "2026-12-04T19:45:36+00:00"}})
        _, _, report = self._run_once()
        guardada = report["stages"]["classification_resumed_with_spend_1"]
        self.assertEqual(guardada["status"], "TIMEOUT")
        self.assertIn("persisted_llm_calls", guardada)
        self.assertIn("preserved_log", guardada)

    def test_teto_de_retomadas_barra_laco(self):
        stages = {"collection": {"status": "PASS", "attempts": 1},
                  "classification": {"status": "TIMEOUT", "attempts": 1,
                                     "log": "classification_01.log",
                                     "started_at": "2026-12-04T19:45:36+00:00"}}
        for n in range(1, core.MAX_CLASSIFICATION_RESUMES + 1):
            stages[f"classification_resumed_with_spend_{n}"] = {"status": "TIMEOUT"}
        self._report(stages)
        with self.assertRaises(RuntimeError) as ctx:
            self._run_once()
        self.assertIn("JEV_CLASSIFICATION_RESUME_LIMIT", str(ctx.exception))

    def test_barreira_sem_resume_dir_permanece_como_defesa(self):
        """Run novo passa por create_run e nunca tem tentativa anterior.

        O caminho e inalcancavel na pratica, por isso a verificacao e no
        codigo: a barreira fica como defesa contra estado incoerente, em vez
        de ser removida junto com a politica antiga.
        """
        import inspect
        src = inspect.getsource(core.overnight_run_one)
        self.assertIn("JEV_INCOMPLETE_WITHOUT_RESUME_DIR", src)
        self.assertIn('if args.resume_dir and attempts_done > 0:', src)


class BudgetSizingTests(unittest.TestCase):
    """O teto JEV e generoso de proposito; o do Tavily segue rigido."""

    def test_constantes_cabem_no_gate(self):
        self.assertLessEqual(core.SUBLOT_SEARCH_MAX * core.JEV_CALLS_PER_SKU,
                             core.SUBLOT_SEARCH_MAX * 2)
        self.assertLessEqual(core.SUBLOT_SEARCH_MAX * core.JEV_TOKENS_PER_SKU,
                             core.SUBLOT_SEARCH_MAX * 4000)

    def test_teto_tem_folga_sobre_o_consumo_medido(self):
        """Medido em 1000 SKUs: ~430 chamadas e ~600 mil tokens."""
        self.assertGreaterEqual(1000 * core.JEV_CALLS_PER_SKU, 430 * 3)
        self.assertGreaterEqual(1000 * core.JEV_TOKENS_PER_SKU, 600_000 * 3)

    def test_custo_do_teto_cheio_continua_irrelevante(self):
        """US$ 0,042 por milhao de tokens de entrada (saida gratuita)."""
        custo = 13_000 * core.JEV_TOKENS_PER_SKU / 1_000_000 * 0.042
        self.assertLess(custo, 5.0, f"US$ {custo:.2f} por 13 mil SKUs")

    def test_busca_paga_segue_limitada_a_uma_por_sku(self):
        cfg = core.read_json(core.ROOT / "pipeline_config.json")
        limites = cfg["collection"]["hard_limits"]
        self.assertEqual(limites["max_requests_per_product"], 1)
        for proibido in ("allow_automatic_retry", "allow_secondary_search",
                         "allow_provider_failover", "allow_extract"):
            self.assertFalse(limites.get(proibido), proibido)
