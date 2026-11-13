"""テーマのラベルの埋め込み（意味の近さを測るための数値の並び）。

手元で動かすモデル（sentence-transformers、既定は多言語の paraphrase-multilingual-MiniLM-L12-v2）を使う。
テーマの文字列を外部のサービスに送らない。モデルは初めて使うときに読み込む（初回だけ Hugging Face から取得する）。
テストやサンプルデータでは、決まった値を返す FixedEmbedder に差し替える。
"""
from __future__ import annotations

import math
import threading
from typing import Protocol


class Embedder(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


def cosine(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class LocalEmbedder:
    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer
                self._model = SentenceTransformer(self.model_name, device="cpu")
        return self._model

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vecs = self._load().encode(list(texts), normalize_embeddings=True, convert_to_numpy=True)
        return [[float(x) for x in v] for v in vecs]


class FixedEmbedder:
    """決まった値を返す埋め込み（テスト・サンプルデータ用）。
    vectors にない文字列には、文字列ごとに決まった（ほかとほぼ直交する）ベクトルを返す。"""

    def __init__(self, vectors: dict[str, list[float]] | None = None, dim: int = 64) -> None:
        self.vectors = dict(vectors or {})
        self.dim = dim

    def _fallback(self, text: str) -> list[float]:
        import hashlib
        h = hashlib.sha256(text.encode("utf-8")).digest()
        v = [((h[i % len(h)] / 255.0) - 0.5) for i in range(self.dim)]
        return v

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = self.vectors.get(t) or self._fallback(t)
            out.append(list(v) + [0.0] * (self.dim - len(v)) if len(v) < self.dim else list(v))
        return out


_default: Embedder | None = None
_default_lock = threading.Lock()


def get_embedder() -> Embedder:
    global _default
    with _default_lock:
        if _default is None:
            from .config import load_meaning_settings
            _default = LocalEmbedder(load_meaning_settings().embedding_model)
    return _default
