"""Dicas locais (sem API, sem Search) para o funil semantico.

Duas fontes, ambas OPCIONAIS e ADITIVAS:

* ``GoldPrior``  - TF-IDF (caracteres) + LinearSVC treinado no Gold revisado
  (Marca + Modelo -> ``Category General | FAMILY``). Devolve os top-k pares
  como candidatos extras para o funil. Nunca decide nada sozinho.
* ``GlinerTypeHints`` - GLiNER extrai, do titulo/snippets ja coletados pelo
  Tavily, trechos que dizem "o que e" o produto (qualquer idioma). Os trechos
  apenas enriquecem o texto de evidencia que o BGE/lexico ja consomem.

Nenhuma das duas escreve em Tipo/Category/FAMILY. Se dependencia, arquivo ou
modelo faltar, o modulo degrada para "sem dica" e registra o motivo.
"""
from __future__ import annotations

import hashlib
import json
import pickle
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence, Tuple

_BLANK = {"", "NAN", "NONE", "N/A", "REVISAR", "UNKNOWN"}
_PAIR_SEP = " | "


def _s(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "nat"} else text


def _key_text(brand: str, model: str) -> str:
    return f"{_s(brand)} {_s(model)}".lower()


def _find(columns: Sequence[str], names: Iterable[str]) -> str:
    folded = {re.sub(r"[^a-z0-9]", "", c.lower()): c for c in columns}
    for name in names:
        hit = folded.get(re.sub(r"[^a-z0-9]", "", name.lower()))
        if hit:
            return hit
    return ""


class GoldPrior:
    """Classificador TF-IDF do Gold. Treino unico, cache em disco."""

    def __init__(self, gold_path: str, valid_pairs: Iterable[Tuple[str, str]],
                 cache_dir: str = ".cache/local_hints", min_pair_support: int = 2,
                 aliases_path: str = ""):
        self.gold_path = Path(gold_path)
        self.valid_pairs = {(_s(a), _s(b)) for a, b in valid_pairs}
        self.cache_dir = Path(cache_dir)
        self.min_pair_support = max(1, int(min_pair_support))
        default_aliases = Path(__file__).resolve().parent / "experiments" / "local_classifier_v5" / "taxonomy_normalization.json"
        self.aliases_path = Path(aliases_path) if aliases_path else default_aliases
        self._aliases = self._read_aliases()
        self.available = False
        self.reason = ""
        self._vec = None
        self._clf = None
        self._labels: List[str] = []
        self.rows = 0
        self._load()

    def _read_aliases(self) -> Dict[Tuple[str, str], Tuple[str, str]]:
        """Equivalencias conservadoras ja revisadas (grafia, plural, typo)."""
        try:
            data = json.loads(self.aliases_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        out: Dict[Tuple[str, str], Tuple[str, str]] = {}
        for row in data.get("pair_aliases", []) or []:
            src, dst = row.get("from") or [], row.get("to") or []
            if len(src) == 2 and len(dst) == 2:
                out[(_s(src[0]).upper(), _s(src[1]).upper())] = (_s(dst[0]), _s(dst[1]))
        return out

    def _fingerprint(self) -> str:
        st = self.gold_path.stat()
        alias_sig = len(self._aliases)
        raw = f"{self.gold_path.resolve()}|{st.st_size}|{int(st.st_mtime)}|{self.min_pair_support}|{len(self.valid_pairs)}|{alias_sig}"
        return hashlib.sha1(raw.encode()).hexdigest()[:16]

    def _load(self) -> None:
        if not self.gold_path.exists():
            self.reason = f"gold ausente: {self.gold_path}"
            return
        try:
            cache = self.cache_dir / f"gold_prior_{self._fingerprint()}.pkl"
            if cache.exists():
                with cache.open("rb") as fh:
                    self._vec, self._clf, self._labels, self.rows = pickle.load(fh)
                self.available = True
                return
            self._train(cache)
        except Exception as exc:  # degrada: dica e opcional
            self.reason = f"{type(exc).__name__}: {exc}"
            self.available = False

    def _train(self, cache: Path) -> None:
        import pandas as pd
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.svm import LinearSVC

        df = pd.read_excel(self.gold_path, dtype=str)
        cols = list(df.columns)
        c_brand = _find(cols, ["Marca", "Brand", "Fabricante"])
        c_model = _find(cols, ["Modelo", "Model"])
        c_cat = _find(cols, ["Category General", "Category"])
        c_fam = _find(cols, ["FAMILY", "Family"])
        if not (c_brand and c_model and c_cat and c_fam):
            self.reason = "gold sem colunas Marca/Modelo/Category General/FAMILY"
            return
        texts: List[str] = []
        labels: List[str] = []
        seen: Dict[str, str] = {}
        conflict: set = set()
        for brand, model, cat, fam in zip(df[c_brand], df[c_model], df[c_cat], df[c_fam]):
            cat, fam = _s(cat), _s(fam)
            if cat.upper() in _BLANK or fam.upper() in _BLANK:
                continue
            cat, fam = self._aliases.get((cat.upper(), fam.upper()), (cat, fam))
            if (cat, fam) not in self.valid_pairs:
                continue
            if cat.upper() == "OTHERS" and fam.upper() == "OTHERS":
                continue  # catch-all nao e dica acionavel
            key = _key_text(brand, model)
            if not key.strip():
                continue
            label = f"{cat}{_PAIR_SEP}{fam}"
            if key in seen and seen[key] != label:
                conflict.add(key)
            seen[key] = label
        for key, label in seen.items():
            if key not in conflict:
                texts.append(key)
                labels.append(label)
        counts: Dict[str, int] = {}
        for label in labels:
            counts[label] = counts.get(label, 0) + 1
        keep = [i for i, label in enumerate(labels) if counts[label] >= self.min_pair_support]
        texts = [texts[i] for i in keep]
        labels = [labels[i] for i in keep]
        if len(set(labels)) < 2:
            self.reason = "gold sem classes suficientes"
            return
        vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True, min_df=1)
        matrix = vec.fit_transform(texts)
        clf = LinearSVC(C=0.5)
        clf.fit(matrix, labels)
        self._vec, self._clf = vec, clf
        self._labels = list(clf.classes_)
        self.rows = len(texts)
        self.available = True
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            with tmp.open("wb") as fh:
                pickle.dump((self._vec, self._clf, self._labels, self.rows), fh)
            tmp.replace(cache)
        except OSError:
            pass  # cache e so conveniencia

    def top_pairs(self, brand: str, model: str, k: int = 5) -> List[Tuple[str, float]]:
        """Top-k ``Category | FAMILY`` com score bruto do SVM (so ranking)."""
        if not self.available:
            return []
        text = _key_text(brand, model)
        if not text.strip():
            return []
        raw = self._clf.decision_function(self._vec.transform([text]))
        scores = [float(x) for x in raw[0]] if getattr(raw, "ndim", 1) == 2 else [-float(raw[0]), float(raw[0])]
        order = sorted(range(len(self._labels)), key=lambda i: (-float(scores[i]), self._labels[i]))[: max(1, k)]
        return [(self._labels[i], float(scores[i])) for i in order]


class GlinerTypeHints:
    """Extracao de 'o que e' via GLiNER multilingue. Carregamento preguicoso."""

    LABEL = "product_type"
    DESCRIPTION = "literal phrase naming the physical product type"

    def __init__(self, model_path: str, threshold: float = 0.45, max_chars: int = 1500, max_phrases: int = 6):
        self.model_path = _s(model_path)
        self.threshold = float(threshold)  # reservado; GLiNER2 nao expoe limiar na chamada
        self.max_chars = int(max_chars)
        self.max_phrases = int(max_phrases)
        self.available = False
        self.reason = ""
        self._model = None
        self._tried = False

    def _ensure(self) -> None:
        """Mesmo carregamento do projeto: gliner2.AutoExtractor, senao gliner legado."""
        if self._tried:
            return
        self._tried = True
        if not self.model_path:
            self.reason = "GLINER_MODEL_PATH vazio"
            return
        try:
            try:
                from gliner2 import AutoExtractor  # type: ignore

                self._model = AutoExtractor.from_pretrained(self.model_path)
                self._legacy = False
            except ImportError:
                from gliner import GLiNER  # type: ignore

                self._model = GLiNER.from_pretrained(self.model_path)
                self._legacy = True
            self.available = True
        except Exception as exc:
            self.reason = f"{type(exc).__name__}: {exc}"
            self.available = False

    def extract(self, text: str) -> List[str]:
        self._ensure()
        if not self.available or not _s(text):
            return []
        body = _s(text)[: self.max_chars]
        try:
            if getattr(self, "_legacy", False):
                spans = self._model.predict_entities(body, [self.LABEL], threshold=self.threshold)
                raw = [_s(r.get("text")) for r in spans or [] if r.get("label") == self.LABEL]
            else:
                result = self._model.extract_entities(body, {self.LABEL: self.DESCRIPTION})
                items = ((result or {}).get("entities") or {}).get(self.LABEL, [])
                raw = [_s(i.get("text") if isinstance(i, dict) else i) for i in (items if isinstance(items, list) else [items])]
        except Exception as exc:
            self.reason = f"{type(exc).__name__}: {exc}"
            return []
        out: List[str] = []
        for phrase in raw:
            phrase = re.sub(r"\s+", " ", phrase).strip(" -|:,.;").lower()
            if 2 <= len(phrase) <= 60 and phrase not in out:
                out.append(phrase)
        return out[: self.max_phrases]
