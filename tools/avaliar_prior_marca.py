#!/usr/bin/env python3
"""Mede, SEM custo e SOMENTE LEITURA, quanto o historico de marcas ja aceitas na
Base Final ajudaria a coleta/classificacao (dica de tipo por marca).

Para cada linha aceita (gold), preve o Tipo pelo tipo dominante das OUTRAS linhas
aceitas da mesma marca (leave-one-out) e mede acerto e cobertura. Tambem conta
quantas linhas pendentes tem marca com dica segura. Nao chama Search nem JEV e
nao altera nenhum arquivo.

Uso:  python tools/avaliar_prior_marca.py [--final CAMINHO.xlsx] [--min-suporte 3]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pipeline_produtos as core  # noqa: E402

BLANK = {"", "REVISAR", "UNKNOWN", "N/A", "NAN", "NONE"}


def _col(df, names):
    return core.find_col(df, names, required=False)


def evaluate(df, min_support: int = 3, safe_share: float = 0.8) -> dict:
    brand_c = _col(df, ["Marca", "Fabricante", "Brand"])
    type_c = _col(df, ["O que é (Tipo)", "Tipo", "Product Type"])
    fam_c = _col(df, ["FAMILY", "Family"])
    if not (brand_c and type_c and fam_c):
        raise RuntimeError("Colunas Marca / O que é (Tipo) / FAMILY nao encontradas")

    gold = []          # (brand_key, tipo, familia)
    pending_brands = []
    for _, row in df.iterrows():
        brand = core.compact(core.safe(row.get(brand_c)))
        if not brand:
            continue
        tipo = core.safe(row.get(type_c)).upper()
        fam = core.safe(row.get(fam_c)).upper()
        if core._baseline_row_accepted(row, df) and tipo not in BLANK and fam not in BLANK:
            gold.append((brand, tipo, fam))
        else:
            pending_brands.append(brand)

    by_brand_type = defaultdict(Counter)
    by_brand_fam = defaultdict(Counter)
    for brand, tipo, fam in gold:
        by_brand_type[brand][tipo] += 1
        by_brand_fam[brand][fam] += 1

    def loo(counters, index):
        covered = top1 = top3 = safe_cov = safe_ok = 0
        for item in gold:
            brand, truth = item[0], item[index]
            counts = counters[brand].copy()
            counts[truth] -= 1                       # leave-one-out
            total = sum(v for v in counts.values() if v > 0)
            if total < min_support:
                continue
            covered += 1
            ranked = [k for k, v in counts.most_common() if v > 0]
            top1 += ranked[0] == truth
            top3 += truth in ranked[:3]
            if counts[ranked[0]] / total >= safe_share:
                safe_cov += 1
                safe_ok += ranked[0] == truth
        n = len(gold) or 1
        return {
            "cobertura_%": round(100.0 * covered / n, 1),
            "acerto_top1_%": round(100.0 * top1 / covered, 1) if covered else None,
            "acerto_top3_%": round(100.0 * top3 / covered, 1) if covered else None,
            f"dica_segura(>={int(safe_share*100)}%)_cobertura_%": round(100.0 * safe_cov / n, 1),
            "dica_segura_acerto_%": round(100.0 * safe_ok / safe_cov, 1) if safe_cov else None,
        }

    safe_brands = {
        b for b, c in by_brand_type.items()
        if sum(c.values()) >= min_support and c.most_common(1)[0][1] / sum(c.values()) >= safe_share
    }
    pend_total = len(pending_brands)
    pend_safe = sum(1 for b in pending_brands if b in safe_brands)
    return {
        "linhas": int(len(df)),
        "aceitas_gold": len(gold),
        "marcas_gold": len(by_brand_type),
        "tipo_por_marca": loo(by_brand_type, 1),
        "familia_por_marca": loo(by_brand_fam, 2),
        "pendentes": pend_total,
        "pendentes_com_dica_segura": pend_safe,
        "pendentes_com_dica_segura_%": round(100.0 * pend_safe / pend_total, 1) if pend_total else None,
        "min_suporte": min_support,
        "observacao": ("Somente leitura. 'Dica segura' = marca com >= min_suporte linhas aceitas "
                       "e tipo dominante >= 80%. So vale usar como dica de consulta se o acerto for alto."),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--final", help="Base Final (padrao: a do pipeline_config.json)")
    parser.add_argument("--min-suporte", type=int, default=3)
    args = parser.parse_args()
    path = Path(args.final) if args.final else None
    if path is None:
        cfg = json.loads((ROOT / "pipeline_config.json").read_text(encoding="utf-8"))
        path = (ROOT / str(cfg["files"]["final"])).resolve()
    df, sheet = core._read_business_sheet(path)
    print(json.dumps({"arquivo": str(path), "aba": sheet,
                      **evaluate(df, min_support=args.min_suporte)},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
