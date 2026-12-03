#!/usr/bin/env python3
"""Avalia, OFFLINE e SEM CUSTO, se GLiNER e TF-IDF do Gold melhoram o funil.

Usa SKUs ja REVISADOS na Base Final que tenham evidencia curada no cache
Tavily. Para cada SKU roda o funil local (BGE + lexical + reranker; SEM JEV,
SEM Search) em 5 bracos e verifica se o Tipo e o par Category|FAMILY revisados
aparecem entre os candidatos que o JEV receberia:

  1 base           funil atual
  2 +gliner        + frases do GLiNER2 no texto de evidencia
  3 +tfidf         + pares do TF-IDF do Gold (treino SEM o grupo do SKU testado)
  4 +ambos
  5 +ambos_sem_rr  + ambos, reranker da taxonomia desligado

Modo --jev (GASTA chamadas do JEV, ~2 por SKU): em vez dos bracos de recall,
roda o JEV real em 2 bracos, sem dicas locais, e mede se ele ESCOLHE certo:

  jev_base      funil atual (reranker da taxonomia ligado)
  jev_sem_rr    mesmo funil com o reranker da taxonomia desligado

Cada SKU e processado nos dois bracos em seguida (ordem alternada), cada braco
com cache proprio, para nao haver contaminacao. Limite de chamadas: --jev-max-calls.

Modo --producao (GASTA chamadas do JEV, ~1 por SKU + 1 por conflito): reproduz o
caminho real depois do funil: JEV -> _clef_auto_gate -> (conflito tipo x par)
repair_type_taxonomy_conflict -> gate de novo. Mede o que iria para a Base Final
(acerto real), a precisao do que o gate aprovaria como AUTO e o "vazamento do
gate": conflitos tipo x par que ficam sem reparo porque o poder veio UNKNOWN
(CLEF_POWER_UNVERIFIED vem antes da checagem de conflito). Para esses casos o
script tambem SIMULA o reparo, para medir quanto a reordenacao do gate ganharia,
sem alterar o pipeline.

NAO altera Base Final, cache, Gold nem pipeline. Grava somente o .xlsx de saida
e um .jsonl de progresso (retomavel com --resume).

Uso:
  python tools/avaliar_funil_hints.py --final "Base Final Produtos Enriquecida.xlsx" ^
      --cache piloto_argentina\\cache.sqlite --gold C:\\p\\Gold_9070.xlsx --n 100
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pipeline_produtos as core  # noqa: E402
from tools.sugerir_sem_evidencia import series_key  # noqa: E402

ARMS = ["base", "+gliner", "+tfidf", "+ambos", "+ambos_sem_rr"]
JEV_ARMS = ["jev_base", "jev_sem_rr"]


def group_key(brand: str, model: str) -> str:
    """Grupo anti-vazamento: marca + serie (prefixo alfabetico) ou marca + 4 chars."""
    series = series_key(brand, model)
    if series:
        return series
    return f"{core.compact(brand)}|{core.compact(model)[:4]}"


def truth_rows(df, rules):
    """Linhas aceitas na Base Final com Tipo e par validos (verdade revisada)."""
    c_b = core.find_col(df, ["Marca", "Brand"])
    c_m = core.find_col(df, ["Modelo", "Model"])
    c_t = core.find_col(df, ["O que é (Tipo)", "Tipo"])
    c_c = core.find_col(df, ["Category General", "Category"])
    c_f = core.find_col(df, ["FAMILY", "Family"])
    out = []
    for _, row in df.iterrows():
        brand, model = core.safe(row.get(c_b)), core.safe(row.get(c_m))
        typ, cat, fam = core.safe(row.get(c_t)), core.safe(row.get(c_c)), core.safe(row.get(c_f))
        if not brand or not model or typ not in rules.types or (cat, fam) not in rules.valid_pairs:
            continue
        if (cat.upper(), fam.upper()) == ("OTHERS", "OTHERS"):
            continue
        if not core._baseline_row_accepted(row, df):
            continue
        out.append({"brand": brand, "model": model, "type": typ, "pair": core._pair_label((cat, fam))})
    return out


class MemoGliner:
    """Embrulha o GLiNER: memoiza por texto e mede tempo/rendimento."""

    def __init__(self, inner):
        self.inner, self.cache, self.seconds, self.calls = inner, {}, 0.0, 0

    @property
    def available(self):
        return getattr(self.inner, "available", True)

    @property
    def reason(self):
        return getattr(self.inner, "reason", "")

    def extract(self, text):
        if text not in self.cache:
            t0 = time.monotonic()
            self.cache[text] = self.inner.extract(text)
            self.seconds += time.monotonic() - t0
            self.calls += 1
        return self.cache[text]


def phrase_hits_type(rules, phrases, typ: str) -> bool:
    names = [typ] + [core.safe(a) for a in ((rules.types.get(typ) or {}).get("aliases") or [])]
    for phrase in phrases:
        folded = core.strip_accents(phrase).casefold()
        if any(n and core.contains_alias_prepared(folded, n) for n in names):
            return True
    return False


def build_filtered_prior(gold_path: str, rules, exclude_groups: set, tmpdir: Path):
    """TF-IDF treinado no Gold SEM os grupos testados (sem vazamento)."""
    import pandas as pd
    import local_hints

    df = pd.read_excel(gold_path, dtype=str).fillna("")
    c_b = core.find_col(df, ["Marca", "Brand", "Fabricante"])
    c_m = core.find_col(df, ["Modelo", "Model"])
    keep = [group_key(b, m) not in exclude_groups for b, m in zip(df[c_b], df[c_m])]
    filtered = df[keep]
    path = tmpdir / "gold_sem_grupos_testados.xlsx"
    filtered.to_excel(path, index=False)
    prior = local_hints.GoldPrior(str(path), rules.valid_pairs, cache_dir=str(tmpdir / "cache"))
    return prior, len(df), len(filtered)


def run_arm(funnel, arm: str, prior, gliner, brand, model, s1):
    funnel._lh_ready = True
    funnel._lh_status = {}
    funnel._lh_k = max(1, getattr(funnel, "_lh_k", 3))
    funnel._lh_prior = prior if arm in {"+tfidf", "+ambos", "+ambos_sem_rr"} else None
    funnel._lh_gliner = gliner if arm in {"+gliner", "+ambos", "+ambos_sem_rr"} else None
    funnel._lh_logged = True
    funnel.rerank_taxonomy = arm != "+ambos_sem_rr"
    t0 = time.monotonic()
    sem = funnel._semantic_candidates(brand, model, s1)
    return sem, time.monotonic() - t0


def summarize(records, n_total):
    import pandas as pd

    rows = []
    for arm in ARMS:
        recs = [r["arms"][arm] for r in records if arm in r["arms"]]
        if not recs:
            continue
        n = len(recs)
        rows.append({
            "Braco": arm, "SKUs": n,
            "Tipo nos candidatos %": round(100 * sum(x["type_hit"] for x in recs) / n, 1),
            "Par nos candidatos %": round(100 * sum(x["pair_hit"] for x in recs) / n, 1),
            "Candidatos de tipo (media)": round(sum(x["n_type"] for x in recs) / n, 1),
            "Candidatos de par (media)": round(sum(x["n_pair"] for x in recs) / n, 1),
            "Segundos/SKU (funil)": round(sum(x["seconds"] for x in recs) / n, 2),
        })
    return pd.DataFrame(rows)


def jev_arm_record(item, data, usage, seconds):
    """Metricas de uma decisao JEV (escolha bruta comparada a verdade revisada)."""
    ptype = core.safe(data.get("product_type"))
    ppair = core.safe(data.get("taxonomy_pair"))
    resolved = core.safe(data.get("decision")) == "RESOLVED"
    type_ok = int(ptype == item["type"])
    pair_ok = int(ppair == item["pair"])
    both = int(type_ok and pair_ok)
    cands = usage.get("semantic_taxonomy_candidates", []) or []
    return {
        "decision": core.safe(data.get("decision")), "type": ptype, "pair": ppair,
        "type_ok": type_ok, "pair_ok": pair_ok, "both_ok": both,
        "resolved": int(resolved), "wrong_resolved": int(resolved and not both),
        "other_or_insufficient": int(ptype in {"REVISAR", ""} or ppair in {"OTHER", "INSUFFICIENT", ""}),
        "pair_in_candidates": int(item["pair"] in cands),
        "type_in_candidates": int(item["type"] in (usage.get("semantic_type_candidates", []) or [])),
        "seconds": round(seconds, 2),
        "semantic_seconds": round(float(usage.get("semantic_seconds", 0.0) or 0.0), 2),
        "rerank_seconds": round(float(usage.get("rerank_seconds", 0.0) or 0.0), 2),
        "tokens": int(usage.get("total_tokens", 0) or 0),
    }


def summarize_jev(records):
    import pandas as pd

    rows = []
    for arm in JEV_ARMS:
        recs = [r["arms"][arm] for r in records if arm in r["arms"]]
        if not recs:
            continue
        n = len(recs)
        resolved = sum(x["resolved"] for x in recs)
        both_ok_resolved = sum(1 for x in recs if x["resolved"] and x["both_ok"])
        rows.append({
            "Braco": arm, "SKUs": n,
            "Tipo certo %": round(100 * sum(x["type_ok"] for x in recs) / n, 1),
            "Par certo %": round(100 * sum(x["pair_ok"] for x in recs) / n, 1),
            "Tipo+par certos %": round(100 * sum(x["both_ok"] for x in recs) / n, 1),
            "Fecha (RESOLVED) %": round(100 * resolved / n, 1),
            "Precisao de quem fecha %": round(100 * both_ok_resolved / resolved, 1) if resolved else None,
            "Fecha errado % (falso positivo)": round(100 * sum(x["wrong_resolved"] for x in recs) / n, 1),
            "OTHER/INSUFFICIENT %": round(100 * sum(x["other_or_insufficient"] for x in recs) / n, 1),
            "Par certo estava nos candidatos %": round(100 * sum(x["pair_in_candidates"] for x in recs) / n, 1),
            "Segundos/SKU (total)": round(sum(x["seconds"] for x in recs) / n, 2),
            "Segundos/SKU (reranker)": round(sum(x["rerank_seconds"] for x in recs) / n, 2),
            "Tokens/SKU": round(sum(x["tokens"] for x in recs) / n),
        })
    return pd.DataFrame(rows)


def run_jev(funnel, chosen, args, tmpdir: Path):
    """Roda os 2 bracos JEV por SKU. Para ao atingir o limite de chamadas."""
    progress = Path(args.out).with_suffix(".jev.jsonl")
    done = {}
    if args.resume and progress.exists():
        for line in progress.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            done[(rec["brand"], rec["model"])] = rec
    elif progress.exists():
        progress.unlink()
    records = list(done.values())

    funnel._lh_ready, funnel._lh_status, funnel._lh_logged = True, {}, True
    funnel._lh_prior = funnel._lh_gliner = None          # sem dicas locais nos dois bracos
    funnel.max_calls_per_run = int(args.jev_max_calls)
    funnel.preflight()
    dbs = {arm: core.ClassificationDB(tmpdir / f"{arm}.sqlite") for arm in JEV_ARMS}

    for idx, (item, s1, raw) in enumerate(chosen, 1):
        if (item["brand"], item["model"]) in done:
            continue
        key = core.business_key(item["brand"], item["model"])
        rec = {"brand": item["brand"], "model": item["model"], "type": item["type"],
               "pair": item["pair"], "arms": {}}
        order = JEV_ARMS if idx % 2 else JEV_ARMS[::-1]
        try:
            for arm in order:
                funnel.db = dbs[arm]
                funnel.rerank_taxonomy = arm == "jev_base"
                t0 = time.monotonic()
                data, _cached, usage = funnel.classify(key, raw.raw_hash, item["brand"], item["model"], s1)
                rec["arms"][arm] = jev_arm_record(item, data, usage, time.monotonic() - t0)
        except core.OperationalPause as exc:
            print(f"\nPAUSA: {exc.code}: {exc}\nResultados parciais mantidos; use --resume para continuar.")
            break
        records.append(rec)
        with progress.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if idx % 5 == 0 or idx == len(chosen):
            print(f"  {idx}/{len(chosen)} SKUs | chamadas JEV: {funnel.api_calls}")
    return [r for r in records if all(a in r["arms"] for a in JEV_ARMS)]


def write_jev_report(records, out: Path, args):
    import pandas as pd

    resumo = summarize_jev(records)
    n = len(records)
    a, b = JEV_ARMS
    only_a = sum(1 for r in records if r["arms"][a]["both_ok"] and not r["arms"][b]["both_ok"])
    only_b = sum(1 for r in records if r["arms"][b]["both_ok"] and not r["arms"][a]["both_ok"])
    pareado = pd.DataFrame([
        {"Metrica": "SKUs com os 2 bracos completos", "Valor": n},
        {"Metrica": "Tipo+par certos SO com reranker (jev_base)", "Valor": only_a},
        {"Metrica": "Tipo+par certos SO sem reranker (jev_sem_rr)", "Valor": only_b},
        {"Metrica": "Semente / max por marca", "Valor": f"{args.seed} / {args.max_per_brand}"},
    ])
    detalhe = pd.DataFrame([{
        "Marca": r["brand"], "Modelo": r["model"], "Tipo revisado": r["type"], "Par revisado": r["pair"],
        **{f"{arm} decisao": r["arms"][arm]["decision"] for arm in JEV_ARMS},
        **{f"{arm} tipo": r["arms"][arm]["type"] for arm in JEV_ARMS},
        **{f"{arm} par": r["arms"][arm]["pair"] for arm in JEV_ARMS},
        **{f"{arm} certo": r["arms"][arm]["both_ok"] for arm in JEV_ARMS},
        **{f"{arm} fecha errado": r["arms"][arm]["wrong_resolved"] for arm in JEV_ARMS},
    } for r in records])
    tmpx = out.with_suffix(".tmp.xlsx")
    with pd.ExcelWriter(tmpx, engine="openpyxl") as xw:
        resumo.to_excel(xw, sheet_name="JEV por braco", index=False)
        pareado.to_excel(xw, sheet_name="Comparacao pareada", index=False)
        detalhe.to_excel(xw, sheet_name="SKUs", index=False)
    tmpx.replace(out)
    print("\n" + resumo.to_string(index=False))
    print("\n" + pareado.to_string(index=False))
    print(f"\nArquivo: {out}  (Base Final, cache, Gold e pipeline NAO foram alterados)")


def _pair_view(rules, data):
    """Tipo/par de uma decisao e se ela seria gravada na Base Final."""
    typ = core.safe(data.get("product_type"))
    cg, fam = core.safe(data.get("category_general")), core.safe(data.get("family"))
    pair = core._pair_label((cg, fam))
    valid = (
        core.safe(data.get("decision")) == "RESOLVED" and typ in rules.types
        and (cg, fam) in rules.valid_pairs and (cg, fam) != ("OTHERS", "OTHERS")
    )
    allowed = core._taxonomy_pairs_for_type(rules, typ) if typ in rules.types else set()
    compat = (not allowed) or (cg, fam) in allowed
    return {"type": typ, "pair": pair, "valid": valid, "compat": compat,
            "power": core.safe(data.get("power")) or "UNKNOWN"}


def production_record(item, funnel, rules, cfg, s1, raw, key):
    """Reproduz a decisao de producao para um SKU (sem tocar em arquivos)."""
    t0 = time.monotonic()
    data, _cached, usage = funnel.classify(key, raw.raw_hash, item["brand"], item["model"], s1)
    auto_ok, reason = core._clef_auto_gate(
        data, usage, rules, s1, cfg, item["brand"], item["model"])
    raw_view = _pair_view(rules, data)
    conflict = raw_view["valid"] and not raw_view["compat"]
    rec = {
        "brand": item["brand"], "model": item["model"], "type": item["type"], "pair": item["pair"],
        "raw": raw_view, "raw_ok": int(raw_view["type"] == item["type"] and raw_view["pair"] == item["pair"]),
        "raw_gate": reason, "raw_auto": int(auto_ok), "conflict": int(conflict),
        "leak": int(conflict and reason == "CLEF_POWER_UNVERIFIED"),
        "repair_called": 0, "repair_resolved": 0, "sim_called": 0,
    }
    repair_enabled = bool(((cfg.get("clef", {}) or {}).get("repair", {}) or {}).get("enabled", True))
    final_data, final_usage, final_reason, final_auto = data, usage, reason, auto_ok
    if conflict and repair_enabled and (reason == "CLEF_TYPE_TAXONOMY_CONFLICT" or rec["leak"]):
        rdata, _hit, rusage = funnel.repair_type_taxonomy_conflict(
            key, raw.raw_hash, item["brand"], item["model"], s1, data, usage)
        resolved = core.safe(rdata.get("decision")) == "RESOLVED"
        merged = core._merge_clef_usage(usage, rusage) if resolved else usage
        r_auto, r_reason = (
            core._clef_auto_gate(rdata, merged, rules, s1, cfg, item["brand"], item["model"])
            if resolved else (False, "REPAIR_INSUFFICIENT"))
        if reason == "CLEF_TYPE_TAXONOMY_CONFLICT":      # caminho real de producao
            rec["repair_called"], rec["repair_resolved"] = 1, int(resolved)
            final_data = rdata if resolved else None
            final_auto, final_reason = r_auto, r_reason
        else:                                             # vazamento: apenas simulacao
            rec["sim_called"] = 1
            sv = _pair_view(rules, rdata) if resolved else None
            rec["sim_written"] = int(bool(sv and sv["valid"] and sv["compat"]))
            rec["sim_ok"] = int(bool(rec["sim_written"] and sv["type"] == item["type"] and sv["pair"] == item["pair"]))
    final_view = _pair_view(rules, final_data) if final_data else None
    if final_view is None:
        written = False
    elif rec["repair_called"]:
        written = bool(final_view["valid"] and final_view["compat"])
    else:
        written = bool(final_view["valid"])
    rec["written"] = int(written)
    rec["final_type"] = final_view["type"] if (final_view and written) else ""
    rec["final_pair"] = final_view["pair"] if (final_view and written) else ""
    rec["final_ok"] = int(written and rec["final_type"] == item["type"] and rec["final_pair"] == item["pair"])
    rec["final_gate"], rec["auto"] = final_reason, int(bool(written and final_auto))
    rec["seconds"] = round(time.monotonic() - t0, 2)
    return rec


def summarize_producao(records):
    import pandas as pd

    n = len(records)
    if not n:
        return pd.DataFrame(columns=["Metrica", "Valor"])

    def pct(a, b):
        return round(100 * a / b, 1) if b else None

    written = [r for r in records if r["written"]]
    auto = [r for r in records if r["auto"]]
    dc = [r for r in written if not r["auto"]]
    conflicts = [r for r in records if r["conflict"]]
    repaired = [r for r in records if r["repair_called"]]
    leaks = [r for r in records if r["leak"]]
    sims = [r for r in leaks if r["sim_called"]]
    gain = sum(r.get("sim_ok", 0) - r["final_ok"] for r in sims)
    rows = [
        ("SKUs avaliados", n),
        ("Escolha bruta do JEV: tipo+par certos %", pct(sum(r["raw_ok"] for r in records), n)),
        ("Gravados na Base Final %", pct(len(written), n)),
        ("ACERTO REAL (gravado e certo) % de todos", pct(sum(r["final_ok"] for r in records), n)),
        ("Precisao do que e gravado %", pct(sum(r["final_ok"] for r in written), len(written))),
        ("Gravado errado % de todos", pct(sum(1 - r["final_ok"] for r in written), n)),
        ("Conflitos tipo x par (escolha bruta)", len(conflicts)),
        ("  reparados pela producao", len(repaired)),
        ("  reparo resolveu", sum(r["repair_resolved"] for r in repaired)),
        ("  certos depois do reparo", sum(r["final_ok"] for r in repaired)),
        ("VAZAMENTO DO GATE (conflito + poder UNKNOWN, sem reparo)", len(leaks)),
        ("  desses, certos hoje", sum(r["final_ok"] for r in leaks)),
        ("  simulacao: certos se o reparo rodasse", sum(r.get("sim_ok", 0) for r in sims)),
        ("  ganho liquido projetado (SKUs)", gain),
        ("Acerto real projetado com a reordenacao %", pct(sum(r["final_ok"] for r in records) + gain, n)),
        ("AUTO_APROVADO: SKUs", len(auto)),
        ("AUTO_APROVADO: cobertura %", pct(len(auto), n)),
        ("AUTO_APROVADO: PRECISAO %", pct(sum(r["final_ok"] for r in auto), len(auto))),
        ("DOUBLE_CHECK (gravado sem AUTO): SKUs", len(dc)),
        ("DOUBLE_CHECK: precisao %", pct(sum(r["final_ok"] for r in dc), len(dc))),
        ("Segundos/SKU", round(sum(r["seconds"] for r in records) / n, 2)),
    ]
    import pandas as pd
    return pd.DataFrame(rows, columns=["Metrica", "Valor"])


def run_producao(funnel, chosen, rules, cfg, args, tmpdir: Path):
    progress = Path(args.out).with_suffix(".producao.jsonl")
    done = {}
    if args.resume and progress.exists():
        for line in progress.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            done[(rec["brand"], rec["model"])] = rec
    elif progress.exists():
        progress.unlink()
    records = list(done.values())
    funnel._lh_ready, funnel._lh_status, funnel._lh_logged = True, {}, True
    funnel._lh_prior = funnel._lh_gliner = None
    funnel.max_calls_per_run = int(args.jev_max_calls)
    funnel.preflight()
    funnel.db = core.ClassificationDB(tmpdir / "producao.sqlite")
    for idx, (item, s1, raw) in enumerate(chosen, 1):
        if (item["brand"], item["model"]) in done:
            continue
        key = core.business_key(item["brand"], item["model"])
        try:
            rec = production_record(item, funnel, rules, cfg, s1, raw, key)
        except core.OperationalPause as exc:
            print(f"\nPAUSA: {exc.code}: {exc}\nResultados parciais mantidos; use --resume para continuar.")
            break
        records.append(rec)
        with progress.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if idx % 5 == 0 or idx == len(chosen):
            print(f"  {idx}/{len(chosen)} SKUs | chamadas JEV: {funnel.api_calls}")
    return records


def write_producao_report(records, out: Path, args):
    import pandas as pd

    resumo = summarize_producao(records)
    detalhe = pd.DataFrame([{
        "Marca": r["brand"], "Modelo": r["model"], "Tipo revisado": r["type"], "Par revisado": r["pair"],
        "JEV tipo": r["raw"]["type"], "JEV par": r["raw"]["pair"], "JEV poder": r["raw"]["power"],
        "JEV certo": r["raw_ok"], "Gate bruto": r["raw_gate"], "Conflito": r["conflict"],
        "Vazamento": r["leak"], "Reparo (producao)": r["repair_called"],
        "Gravado": r["written"], "Tipo gravado": r["final_type"], "Par gravado": r["final_pair"],
        "Certo": r["final_ok"], "AUTO": r["auto"], "Gate final": r["final_gate"],
        "Simulacao reparo certo": r.get("sim_ok", ""),
    } for r in records])
    tmpx = out.with_suffix(".tmp.xlsx")
    with pd.ExcelWriter(tmpx, engine="openpyxl") as xw:
        resumo.to_excel(xw, sheet_name="Producao", index=False)
        detalhe.to_excel(xw, sheet_name="SKUs", index=False)
    tmpx.replace(out)
    print("\n" + resumo.to_string(index=False))
    print(f"\nArquivo: {out}  (Base Final, cache, Gold e pipeline NAO foram alterados)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--final", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--gold", required=True)
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--max-per-brand", type=int, default=3)
    ap.add_argument("--config", default="pipeline_config.json")
    ap.add_argument("--out", default="Avaliacao_Funil_Hints.xlsx")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--jev", action="store_true",
                    help="roda o JEV real em 2 bracos (reranker ligado/desligado); GASTA chamadas")
    ap.add_argument("--jev-max-calls", type=int, default=260)
    ap.add_argument("--producao", action="store_true",
                    help="reproduz JEV + gate + reparo (acerto real); GASTA ~1-2 chamadas por SKU")
    ap.add_argument("--reranker", choices=["config", "on", "off"], default="config",
                    help="reranker da taxonomia no modo --producao (padrao: o da config)")
    args = ap.parse_args(argv)

    import os
    import pandas as pd

    core.setup_logging(False)
    os.chdir(ROOT)
    core.load_env_file(ROOT / ".env")
    cfg = core.read_json(ROOT / args.config if not Path(args.config).is_absolute() else Path(args.config))
    rules = core.Rules(ROOT / "regras_negocio.json")
    engine = core.DeterministicEngine(rules, cfg)
    store = core.TavilyReadOnlyStore(Path(args.cache))

    final = pd.read_excel(args.final, dtype=str).fillna("")
    pool = truth_rows(final, rules)
    random.Random(args.seed).shuffle(pool)
    print(f"Linhas revisadas elegiveis na Base Final: {len(pool)}")

    # 1) escolher SKUs com evidencia curada no cache
    chosen, per_brand = [], defaultdict(int)
    for item in pool:
        if len(chosen) >= args.n:
            break
        brand_key = core.compact(item["brand"])
        if per_brand[brand_key] >= args.max_per_brand:
            continue
        raw = store.get(item["brand"], item["model"])
        if raw.state not in {"RAW_OK", "RAW_OK_MERGED"} or not isinstance((raw.payload or {}).get("_collection"), dict):
            continue
        s1 = engine.classify(item["brand"], item["model"], raw.payload or {})
        if not s1.sources:
            continue
        per_brand[brand_key] += 1
        chosen.append((item, s1, raw))
    print(f"SKUs com evidencia curada no cache selecionados: {len(chosen)} (alvo {args.n})")
    if not chosen:
        print("Nenhum SKU elegivel. Verifique --final e --cache.")
        return 1

    # 2) TF-IDF sem os grupos testados
    tmp = Path(tempfile.mkdtemp(prefix="avaliar_funil_"))
    if args.producao:
        tmp = Path(tempfile.mkdtemp(prefix="avaliar_funil_prod_"))
        jev_model = core.safe((cfg.get("jev", {}) or {}).get("model")) or "jev-latest"
        funnel = core.ClefFunnelClassifier(rules=rules, cfg=cfg, db=None, provider="jev", model=jev_model)
        if args.reranker != "config":
            funnel.rerank_taxonomy = args.reranker == "on"
        print(f"MODO PRODUCAO: ate {args.jev_max_calls} chamadas | modelo {jev_model} | "
              f"reranker taxonomia: {'ligado' if funnel.rerank_taxonomy else 'desligado'} | {len(chosen)} SKUs")
        records = run_producao(funnel, chosen, rules, cfg, args, tmp)
        if not records:
            print("Nenhum SKU completou.")
            return 1
        write_producao_report(records, Path(args.out), args)
        return 0
    if args.jev:
        tmp = Path(tempfile.mkdtemp(prefix="avaliar_funil_jev_"))
        jev_model = core.safe((cfg.get("jev", {}) or {}).get("model")) or "jev-latest"
        funnel = core.ClefFunnelClassifier(rules=rules, cfg=cfg, db=None, provider="jev", model=jev_model)
        print(f"MODO JEV: ate {args.jev_max_calls} chamadas | modelo {jev_model} | "
              f"{len(chosen)} SKUs x 2 bracos")
        records = run_jev(funnel, chosen, args, tmp)
        if not records:
            print("Nenhum SKU completou os 2 bracos.")
            return 1
        write_jev_report(records, Path(args.out), args)
        return 0

    groups = {group_key(i["brand"], i["model"]) for i, _, _ in chosen}
    prior, gold_rows, kept = build_filtered_prior(args.gold, rules, groups, tmp)
    print(f"Gold: {gold_rows} linhas; treino sem os grupos testados: {kept}; "
          f"TF-IDF: {'ok' if prior.available else 'INDISPONIVEL: ' + prior.reason}")

    # 3) funil unico reutilizado entre bracos (modelos carregados uma vez)
    funnel = core.ClefFunnelClassifier(rules=rules, cfg=cfg, db=None, provider="jev")
    import local_hints

    gliner_path = core.safe((cfg.get("local_hints", {}) or {}).get("gliner_model")) or core.safe(os.getenv("GLINER_MODEL_PATH"))
    gliner = MemoGliner(local_hints.GlinerTypeHints(gliner_path))
    funnel._lh_k = int((cfg.get("local_hints", {}) or {}).get("top_k_pairs", 3) or 3)

    progress = Path(args.out).with_suffix(".jsonl")
    done = {}
    if args.resume and progress.exists():
        for line in progress.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            done[(rec["brand"], rec["model"])] = rec
    elif progress.exists():
        progress.unlink()

    records = list(done.values())
    for idx, (item, s1, _raw) in enumerate(chosen, 1):
        key = (item["brand"], item["model"])
        if key in done:
            continue
        rec = {"brand": item["brand"], "model": item["model"], "type": item["type"],
               "pair": item["pair"], "arms": {}}
        for arm in ARMS:
            sem, secs = run_arm(funnel, arm, prior, gliner, item["brand"], item["model"], s1)
            rec["arms"][arm] = {
                "type_hit": int(item["type"] in sem["type_candidates"]),
                "pair_hit": int(item["pair"] in sem["taxonomy_candidates"]),
                "n_type": len(sem["type_candidates"]),
                "n_pair": len(sem["taxonomy_candidates"]),
                "seconds": round(secs, 2),
            }
            if arm == "+ambos":
                rec["gliner_phrases"] = (sem.get("local_hints") or {}).get("phrases", [])
                rec["tfidf_pairs"] = (sem.get("local_hints") or {}).get("pairs", [])
                rec["gliner_hit_type"] = int(phrase_hits_type(rules, rec["gliner_phrases"], item["type"]))
        top = prior.top_pairs(item["brand"], item["model"], 5) if prior.available else []
        labels = [p for p, _ in top]
        rec["tfidf_top1"] = int(bool(labels) and labels[0] == item["pair"])
        rec["tfidf_top3"] = int(item["pair"] in labels[:3])
        rec["tfidf_top5"] = int(item["pair"] in labels[:5])
        records.append(rec)
        with progress.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if idx % 5 == 0 or idx == len(chosen):
            print(f"  {idx}/{len(chosen)} SKUs")

    # 4) relatorio
    resumo = summarize(records, len(chosen))
    n = len(records)
    with_phrase = sum(1 for r in records if r.get("gliner_phrases"))
    hits = sum(r.get("gliner_hit_type", 0) for r in records)
    extra = pd.DataFrame([
        {"Metrica": "SKUs avaliados", "Valor": n},
        {"Metrica": "GLiNER: SKUs com alguma frase (%)", "Valor": round(100 * with_phrase / n, 1)},
        {"Metrica": "GLiNER: frase bate com o tipo revisado (% dos SKUs)", "Valor": round(100 * hits / n, 1)},
        {"Metrica": "GLiNER: frase bate (% dos que devolveram frase)", "Valor": round(100 * hits / with_phrase, 1) if with_phrase else None},
        {"Metrica": "GLiNER: segundos por chamada", "Valor": round(gliner.seconds / gliner.calls, 2) if gliner.calls else None},
        {"Metrica": "GLiNER disponivel", "Valor": "sim" if gliner.available else f"NAO: {gliner.reason}"},
        {"Metrica": "TF-IDF (sem o grupo testado): par no 1o (%)", "Valor": round(100 * sum(r["tfidf_top1"] for r in records) / n, 1)},
        {"Metrica": "TF-IDF: par nos 3 primeiros (%)", "Valor": round(100 * sum(r["tfidf_top3"] for r in records) / n, 1)},
        {"Metrica": "TF-IDF: par nos 5 primeiros (%)", "Valor": round(100 * sum(r["tfidf_top5"] for r in records) / n, 1)},
        {"Metrica": "Semente / max por marca", "Valor": f"{args.seed} / {args.max_per_brand}"},
    ])
    detalhe = pd.DataFrame([{
        "Marca": r["brand"], "Modelo": r["model"], "Tipo revisado": r["type"], "Par revisado": r["pair"],
        **{f"{arm} tipo": r["arms"][arm]["type_hit"] for arm in ARMS},
        **{f"{arm} par": r["arms"][arm]["pair_hit"] for arm in ARMS},
        "Frases GLiNER": " | ".join(r.get("gliner_phrases", [])),
        "GLiNER bate tipo": r.get("gliner_hit_type", 0),
        "Pares TF-IDF (usados)": " || ".join(r.get("tfidf_pairs", [])),
        "TF-IDF top1": r["tfidf_top1"], "TF-IDF top3": r["tfidf_top3"], "TF-IDF top5": r["tfidf_top5"],
    } for r in records])
    out = Path(args.out)
    tmpx = out.with_suffix(".tmp.xlsx")
    with pd.ExcelWriter(tmpx, engine="openpyxl") as xw:
        resumo.to_excel(xw, sheet_name="Resumo por braco", index=False)
        extra.to_excel(xw, sheet_name="GLiNER e TF-IDF", index=False)
        detalhe.to_excel(xw, sheet_name="SKUs", index=False)
    tmpx.replace(out)
    print("\n" + resumo.to_string(index=False))
    print("\n" + extra.to_string(index=False))
    print(f"\nArquivo: {out}  (Base Final, cache, Gold e pipeline NAO foram alterados)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
