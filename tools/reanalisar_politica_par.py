#!/usr/bin/env python3
"""Reanalisa, OFFLINE e SEM CUSTO, quem deveria decidir Category General | FAMILY.

Nao chama Search, nao chama JEV, nao toca na Base Final, no cache, no Gold nem
no pipeline. Le o .producao.jsonl ja gravado por
``tools/avaliar_funil_hints.py --producao`` (que guarda a resposta real do JEV
por SKU) e recalcula o par por outras politicas, usando o TEXTO DE EVIDENCIA
REAL do cache Tavily -- o mesmo ``taxonomy_evidence_text`` que o pipeline usa.

Politicas comparadas:

  hoje        o par vem do JEV (comportamento atual do funil Clef)
  hibrido     o par vem de regras_negocio.json quando existe TAXONOMY_RULE ou
              TAXONOMY_EVIDENCE_RULES para o tipo; o do JEV so quando a origem
              seria apenas fallback_pair/UNMAPPED
  deterministico  o par vem sempre de map_taxonomy (principio de design
              "nenhum provider decide taxonomia", ao pe da letra)

Com --fan-blower-fan as tres politicas sao recalculadas tambem com a regra de
FAN apontando para OTHERS | BLOWER FAN (a convencao do Gold), para separar o
ganho dessa regra do ganho da politica.

Mede ainda o efeito de restringir ``_taxonomy_pairs_for_type`` as
TAXONOMY_EVIDENCE_RULES que de fato valem para o SKU: quantos conflitos
tipo x par o gate passaria a enxergar (hoje regras de um unico brand/model
liberam o par para o tipo inteiro).

Uso:
  python tools/reanalisar_politica_par.py --jsonl Avaliacao_Producao.producao.jsonl ^
      --cache .\\cache_tavily.sqlite [--fan-blower-fan] [--out Reanalise_Par.xlsx]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pipeline_produtos as core  # noqa: E402

RULE_ORIGINS = ("TAXONOMY_RULE", "TAXONOMY_EVIDENCE")
POLICIES = ("hoje", "hibrido", "deterministico")


def read_records(path: Path):
    """SKUs gravados na Base Final pela avaliacao de producao."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if int(rec.get("written", 0) or 0) != 1:
            continue
        if not core.safe(rec.get("final_type")):
            continue
        out.append(rec)
    return out


def scoped_pairs_for_type(rules, product_type: str, brand: str, model: str) -> set:
    """``_taxonomy_pairs_for_type`` restrito ao SKU.

    Identica a versao de producao, exceto que uma TAXONOMY_EVIDENCE_RULES com
    ``brand``/``model_regex`` so entra quando o SKU casa com ela.
    """
    import re

    typ = core.safe(product_type)
    pairs = set()
    for row in rules.taxonomy_rules:
        if core.safe(row.get("primary_type")) != typ:
            continue
        pair = (core.safe(row.get("category_general")), core.safe(row.get("family")))
        if pair in rules.valid_pairs:
            pairs.add(pair)
    for row in rules.taxonomy_evidence_rules:
        if core.safe(row.get("primary_type")) != typ:
            continue
        rule_brand = core.safe(row.get("brand"))
        if rule_brand and core.canonical_display(rule_brand) != core.canonical_display(brand):
            continue
        rx = core.safe(row.get("model_regex"))
        if rx and not re.search(rx, core.safe(model), flags=re.I):
            continue
        pair = (core.safe(row.get("category_general")), core.safe(row.get("family")))
        if pair in rules.valid_pairs:
            pairs.add(pair)
    fb = (rules.types.get(typ, {}) or {}).get("fallback_pair")
    if isinstance(fb, list) and len(fb) >= 2:
        pair = (core.safe(fb[0]), core.safe(fb[1]))
        if pair in rules.valid_pairs:
            pairs.add(pair)
    return pairs


def rules_with_fan_blower(tmpdir: Path):
    """Copia das regras com FAN -> OTHERS | BLOWER FAN (convencao do Gold)."""
    data = json.loads((core.ROOT / "regras_negocio.json").read_text(encoding="utf-8-sig"))
    changed = 0
    for row in data.get("TAXONOMY_RULES", []) or []:
        if core.safe(row.get("primary_type")) == "FAN" and core.safe(row.get("family")) == "FAN":
            row["category_general"], row["family"] = "OTHERS", "BLOWER FAN"
            changed += 1
    types = data.get("PRODUCT_TYPES", {}) or {}
    fb = (types.get("FAN", {}) or {}).get("fallback_pair")
    if isinstance(fb, list) and len(fb) >= 2 and core.safe(fb[1]) == "FAN":
        types["FAN"]["fallback_pair"] = ["OTHERS", "BLOWER FAN"]
        changed += 1
    out = tmpdir / "regras_fan_blower.json"
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return core.Rules(out), changed


def deterministic_pair(rules, engine, store, rec):
    """map_taxonomy com o texto de evidencia real do cache. ('', '') se indisponivel."""
    brand, model = core.safe(rec["brand"]), core.safe(rec["model"])
    typ = core.safe(rec.get("final_type"))
    power = core.safe((rec.get("raw") or {}).get("power")) or "UNKNOWN"
    raw = store.get(brand, model)
    if raw.state not in {"RAW_OK", "RAW_OK_MERGED"}:
        return "", "", "SEM_CACHE"
    s1 = engine.classify(brand, model, raw.payload or {})
    evidence = core.taxonomy_evidence_text(s1.sources, typ)
    cg, fam, why = rules.map_taxonomy(typ, power, evidence, brand, model)
    return core._pair_label((cg, fam)), core.safe(why).split(":")[0], len(evidence)


def pair_for_policy(policy: str, rec, det_pair: str, origin: str) -> str:
    jev = core.safe(rec.get("final_pair"))
    if policy == "hoje" or not det_pair:
        return jev
    if policy == "deterministico":
        return det_pair
    return det_pair if origin in RULE_ORIGINS else jev


def analyse(records, rules, engine, store, label: str):
    rows = []
    for rec in records:
        det_pair, origin, ev = deterministic_pair(rules, engine, store, rec)
        truth_type, truth_pair = core.safe(rec["type"]), core.safe(rec["pair"])
        type_ok = core.safe(rec.get("final_type")) == truth_type
        row = {
            "variante": label,
            "Marca": rec["brand"], "Modelo": rec["model"],
            "Tipo revisado": truth_type, "Tipo gravado": core.safe(rec.get("final_type")),
            "Tipo certo": int(type_ok),
            "Par revisado": truth_pair, "Par JEV": core.safe(rec.get("final_pair")),
            "Par regra": det_pair, "Origem regra": origin,
            "Evidencia (chars)": ev, "AUTO": int(rec.get("auto", 0) or 0),
        }
        for pol in POLICIES:
            pair = pair_for_policy(pol, rec, det_pair, origin)
            row[f"par {pol}"] = pair
            row[f"ok {pol}"] = int(type_ok and pair == truth_pair)
        rows.append(row)
    return rows


def summarize(rows, n_total: int):
    import pandas as pd

    out = []
    for label in dict.fromkeys(r["variante"] for r in rows):
        sub = [r for r in rows if r["variante"] == label]
        auto = [r for r in sub if r["AUTO"]]
        rec = {"Variante": label, "SKUs gravados": len(sub)}
        for pol in POLICIES:
            rec[f"acerto {pol} %"] = round(100 * sum(r[f"ok {pol}"] for r in sub) / n_total, 1)
        for pol in POLICIES:
            rec[f"AUTO {pol} %"] = (
                round(100 * sum(r[f"ok {pol}"] for r in auto) / len(auto), 1) if auto else None
            )
        out.append(rec)
    return pd.DataFrame(out)


def by_origin(rows, label: str):
    import pandas as pd

    sub = [r for r in rows if r["variante"] == label]
    out = []
    for origin in sorted({r["Origem regra"] for r in sub}):
        s = [r for r in sub if r["Origem regra"] == origin]
        tc = [r for r in s if r["Tipo certo"]]
        out.append({
            "Origem da regra": origin, "SKUs": len(s), "Tipo certo": len(tc),
            "Par JEV certo": sum(1 for r in tc if r["Par JEV"] == r["Par revisado"]),
            "Par regra certo": sum(1 for r in tc if r["Par regra"] == r["Par revisado"]),
        })
    return pd.DataFrame(out)


def gate_scope_effect(records, rules, store, engine):
    """Conflitos tipo x par que o gate passaria a ver com o escopo corrigido."""
    novos, perdidos = [], []
    for rec in records:
        brand, model = core.safe(rec["brand"]), core.safe(rec["model"])
        typ = core.safe(rec.get("final_type"))
        pair = core._split_pair_label(core.safe(rec.get("final_pair")))
        if not typ or not all(pair):
            continue
        wide = core._taxonomy_pairs_for_type(rules, typ)
        tight = scoped_pairs_for_type(rules, typ, brand, model)
        conflito_hoje = bool(wide) and pair not in wide
        conflito_novo = bool(tight) and pair not in tight
        if conflito_novo and not conflito_hoje:
            novos.append({"Marca": brand, "Modelo": model, "Tipo": typ,
                          "Par JEV": core.safe(rec.get("final_pair")),
                          "Par revisado": core.safe(rec["pair"]),
                          "Certo hoje": int(rec.get("final_ok", 0) or 0)})
        elif conflito_hoje and not conflito_novo:
            perdidos.append({"Marca": brand, "Modelo": model, "Tipo": typ})
    return novos, perdidos


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jsonl", required=True, help="Avaliacao_Producao.producao.jsonl")
    ap.add_argument("--cache", required=True, help="cache Tavily (somente leitura)")
    ap.add_argument("--config", default="pipeline_config.json")
    ap.add_argument("--fan-blower-fan", action="store_true",
                    help="tambem recalcula com a regra de FAN -> OTHERS | BLOWER FAN")
    ap.add_argument("--out", default="Reanalise_Par.xlsx")
    args = ap.parse_args(argv)

    import os
    import pandas as pd

    core.setup_logging(False)
    os.chdir(ROOT)
    core.load_env_file(ROOT / ".env")
    cfg_path = Path(args.config)
    cfg = core.read_json(cfg_path if cfg_path.is_absolute() else ROOT / cfg_path)
    rules = core.Rules(ROOT / "regras_negocio.json")
    engine = core.DeterministicEngine(rules, cfg)
    store = core.TavilyReadOnlyStore(Path(args.cache))

    records = read_records(Path(args.jsonl))
    print(f"SKUs gravados no .jsonl: {len(records)}")
    if not records:
        print("Nada a reanalisar. Rode antes: avaliar_funil_hints.py --producao")
        return 1

    rows = analyse(records, rules, engine, store, "regras atuais")
    sem_cache = sum(1 for r in rows if r["Origem regra"] == "SEM_CACHE")
    if sem_cache:
        print(f"AVISO: {sem_cache} SKU(s) sem cache utilizavel; mantidos na politica do JEV.")

    tmp = Path(tempfile.mkdtemp(prefix="reanalise_par_"))
    if args.fan_blower_fan:
        rules_fan, changed = rules_with_fan_blower(tmp)
        print(f"Variante FAN -> BLOWER FAN: {changed} entrada(s) alterada(s) em memoria")
        engine_fan = core.DeterministicEngine(rules_fan, cfg)
        rows += analyse(records, rules_fan, engine_fan, store, "FAN -> BLOWER FAN")

    resumo = summarize(rows, len(records))
    origens = by_origin(rows, "regras atuais")
    novos, perdidos = gate_scope_effect(records, rules, store, engine)

    mudou = [r for r in rows if r["variante"] == "regras atuais" and r["ok hoje"] != r["ok hibrido"]]
    escopo = pd.DataFrame(novos) if novos else pd.DataFrame(columns=["Marca", "Modelo", "Tipo"])
    detalhe = pd.DataFrame(rows)
    out = Path(args.out)
    tmpx = out.with_suffix(".tmp.xlsx")
    with pd.ExcelWriter(tmpx, engine="openpyxl") as xw:
        resumo.to_excel(xw, sheet_name="Politicas", index=False)
        origens.to_excel(xw, sheet_name="Por origem", index=False)
        escopo.to_excel(xw, sheet_name="Escopo do gate", index=False)
        pd.DataFrame(mudou).to_excel(xw, sheet_name="Quem muda", index=False)
        detalhe.to_excel(xw, sheet_name="SKUs", index=False)
    tmpx.replace(out)

    print("\n=== ACERTO tipo+par por politica (base: SKUs gravados) ===")
    print(resumo.to_string(index=False))
    print("\n=== Quem decide melhor, por origem da regra (regras atuais) ===")
    print(origens.to_string(index=False))
    print(f"\n=== Escopo do gate: conflitos novos detectados: {len(novos)} "
          f"| conflitos que deixariam de existir: {len(perdidos)} ===")
    if novos:
        print(pd.DataFrame(novos).to_string(index=False))
    ganho = sum(r["ok hibrido"] - r["ok hoje"] for r in rows if r["variante"] == "regras atuais")
    print(f"\nGanho liquido do hibrido: {ganho:+d} SKU(s) em {len(records)}")
    print(f"Arquivo: {out}  (Base Final, cache, Gold, regras e pipeline NAO foram alterados)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
