#!/usr/bin/env python3
"""Sugere Category General | FAMILY para SKUs SEM EVIDENCIA do Tavily.

SOMENTE LEITURA sobre a Base Final: nao grava nela, nao chama Search nem JEV.
Gera uma planilha de sugestoes para revisao humana. Nada aqui vira
classificacao oficial: o Tipo nunca recebe texto livre.

Fontes de sugestao (todas locais):
  1. texto do Modelo  - alias de PRODUCT_TYPE do regras_negocio.json aparece
                        como palavra inteira no proprio Modelo (ex.: EXT FAN,
                        EXAUSTOR nao, mas FAN sim) -> pares do tipo;
  2. tfidf do Gold    - GoldPrior (Marca+Modelo parecidos com linhas revisadas);
  3. irmaos de serie  - SKUs ja classificados da mesma marca e mesma serie
                        (modelo sem os 2 ultimos caracteres).

Concordancia: ALTA = 2+ fontes no mesmo par; MEDIA = 1 fonte forte
(irmaos >=3 no mesmo par, ou tfidf top-1); BAIXA = o resto.

Uso:  python tools/sugerir_sem_evidencia.py --final "Base Final ....xlsx"
          [--gold C:\\p\\Gold_9070.xlsx] [--out Sugestoes_Sem_Evidencia.xlsx]
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pipeline_produtos as core  # noqa: E402

NO_EVIDENCE_ACTION = "REVISAR_MANUAL_SEM_EVIDENCIA"
NO_EVIDENCE_STATUS = "COLETADO_SEM_EVIDENCIA_ALVO"
PAIR_SEP = " | "


_SERIES_PREFIX = re.compile(r"^\d?[a-z]{2,}")


def series_key(brand: str, model: str) -> str:
    """Marca + prefixo alfabetico do modelo (ex.: CTC 8442 -> ctc|ctc;
    3SHF1100 -> czerweny|3shf). Modelos so numericos nao tem serie."""
    b, m = core.compact(brand), core.compact(model)
    hit = _SERIES_PREFIX.match(m) if (b and m) else None
    return f"{b}|{hit.group(0)}" if hit else ""


def _pair_text(pair) -> str:
    return f"{pair[0]}{PAIR_SEP}{pair[1]}"


def model_text_pairs(rules, model: str):
    """Tipos cujo alias aparece como palavra inteira no Modelo -> pares."""
    folded = core.strip_accents(core.safe(model)).casefold()
    if not folded.strip():
        return None, []
    best_type, best_len = "", 0
    for typ, meta in rules.types.items():
        names = [typ] + [core.safe(a) for a in ((meta or {}).get("aliases") or [])]
        for name in names:
            if name and len(name) > best_len and core.contains_alias_prepared(folded, name):
                best_type, best_len = typ, len(name)
    if not best_type:
        return None, []
    pairs = sorted(core._taxonomy_pairs_for_type(rules, best_type))
    return best_type, [_pair_text(p) for p in pairs[:2]]


def build_suggestions(df, rules, prior=None, min_sibling_support: int = 3, min_share: float = 0.7):
    brand_c = core.find_col(df, ["Marca", "Brand"], required=True)
    model_c = core.find_col(df, ["Modelo", "Model"], required=True)
    cat_c = core.find_col(df, ["Category General", "Category"], required=True)
    fam_c = core.find_col(df, ["FAMILY", "Family"], required=True)
    act_c = core.find_col(df, ["Próxima Ação", "Proxima Acao"], required=False)
    st_c = core.find_col(df, ["Status", "Status Coleta"], required=False)

    siblings = defaultdict(Counter)
    targets = []
    for _, row in df.iterrows():
        brand, model = core.safe(row.get(brand_c)), core.safe(row.get(model_c))
        cat, fam = core.safe(row.get(cat_c)), core.safe(row.get(fam_c))
        action = core.safe(row.get(act_c)) if act_c else ""
        status = core.safe(row.get(st_c)) if st_c else ""
        if action == NO_EVIDENCE_ACTION or status == NO_EVIDENCE_STATUS:
            targets.append((brand, model))
            continue
        if (cat, fam) in rules.valid_pairs and (cat.upper(), fam.upper()) != ("OTHERS", "OTHERS"):
            key = series_key(brand, model)
            if key:
                siblings[key][_pair_text((cat, fam))] += 1

    out = []
    for brand, model in targets:
        votes = defaultdict(set)      # par -> fontes
        detail = {}
        typ, mt_pairs = model_text_pairs(rules, model)
        for pair in mt_pairs:
            votes[pair].add("texto_modelo")
            detail.setdefault(pair, []).append(f"tipo={typ}")
        top_tfidf = ""
        if prior is not None and getattr(prior, "available", False):
            ranked = prior.top_pairs(brand, model, 3)
            for i, (pair, _score) in enumerate(ranked):
                votes[pair].add("tfidf_gold")
                detail.setdefault(pair, []).append(f"tfidf#{i + 1}")
                if i == 0:
                    top_tfidf = pair
        sib = siblings.get(series_key(brand, model), Counter())
        total = sum(sib.values())
        for pair, n in sib.most_common(2):
            if n >= 2 and n / total >= min_share:
                votes[pair].add("irmaos_serie")
                detail.setdefault(pair, []).append(f"irmaos={n}/{total}")
            else:
                sib = Counter({k: v for k, v in sib.items() if k != pair})

        def strength(pair):
            strong = (
                ("irmaos_serie" in votes[pair] and sib.get(pair, 0) >= min_sibling_support)
                or pair == top_tfidf or "texto_modelo" in votes[pair]
            )
            return (len(votes[pair]), int(strong), sib.get(pair, 0), pair)

        ranked = sorted(votes, key=lambda p: tuple(-x if isinstance(x, int) else x for x in strength(p)))
        row_out = {"Marca": brand, "Modelo": model}
        for i in range(3):
            pair = ranked[i] if i < len(ranked) else ""
            row_out[f"Sugestao {i + 1}"] = pair
            row_out[f"Fontes {i + 1}"] = (
                ", ".join(sorted(votes[pair])) + " (" + "; ".join(detail[pair]) + ")" if pair else ""
            )
        if ranked:
            n_src, strong = strength(ranked[0])[0], strength(ranked[0])[1]
            row_out["Concordancia"] = "ALTA" if n_src >= 2 else ("MEDIA" if strong else "BAIXA")
        else:
            row_out["Concordancia"] = "SEM_SUGESTAO"
        out.append(row_out)
    return out


def generate(final_path, out_path, rules, gold_path: str = "") -> dict:
    """Le a Base Final (somente leitura) e grava a planilha de sugestoes."""
    import pandas as pd

    df = pd.read_excel(final_path, dtype=str).fillna("")
    prior = None
    tfidf = "desligado"
    if gold_path:
        import local_hints

        prior = local_hints.GoldPrior(gold_path, rules.valid_pairs)
        tfidf = "ok" if prior.available else f"indisponivel ({prior.reason})"
    rows = build_suggestions(df, rules, prior)
    result = pd.DataFrame(rows)
    by_conc = dict(Counter(result["Concordancia"])) if len(result) else {}
    summary = pd.DataFrame({"Concordancia": list(by_conc), "SKUs": list(by_conc.values())})
    out = Path(out_path)
    tmp = out.with_suffix(".tmp.xlsx")
    with pd.ExcelWriter(tmp, engine="openpyxl") as xw:
        result.to_excel(xw, sheet_name="Sugestoes", index=False)
        summary.to_excel(xw, sheet_name="Resumo", index=False)
    tmp.replace(out)
    return {"file": str(out), "total": len(result), "by_concordancia": by_conc, "tfidf": tfidf}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--final", required=True)
    ap.add_argument("--gold", default="")
    ap.add_argument("--out", default="Sugestoes_Sem_Evidencia.xlsx")
    args = ap.parse_args(argv)
    rules = core.Rules(core.ROOT / "regras_negocio.json")
    info = generate(args.final, args.out, rules, args.gold)
    print(f"TF-IDF do Gold: {info['tfidf']}")
    print(f"SKUs sem evidencia: {info['total']} | por concordancia: {info['by_concordancia']}")
    print(f"Arquivo: {info['file']}  (Base Final NAO foi alterada)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
