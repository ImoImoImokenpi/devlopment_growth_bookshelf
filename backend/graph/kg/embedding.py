"""埋め込み（意味の近さを測るための数値の並び）。

手元で動かすモデル（sentence-transformers）を使い、テーマ・発話・内容紹介を外部のサービスに送らない。
モデルは初めて使うときに読み込む（初回だけ Hugging Face から重みを取得する）。

モデルは設定で選ぶ（config/meaning.json と config/recommend.json の embedding_model）。使えるのは MODELS の3つ:
  sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2（既定。接頭辞なし）
  cl-nagoya/ruri-v3-130m・cl-nagoya/ruri-v3-310m（transformers 4.48 以上が要る。用途ごとに接頭辞を付ける）

呼び出し側は encode(texts, purpose=...) の形で使い、接頭辞を直接書かない。purpose:
  semantic … テーマどうし・テーマと件名の比較（3.3 のテーマの統合）、拡張の提案
  query    … 照合の第1段（4.3）の本人の言葉
  document … 照合の第1段の内容紹介

保存する埋め込み（Theme・Subject）は、モデルごとにプロパティを分ける（embedding_minilm・embedding_ruri130m など。
embedding_prop）。前の版の `embedding` は MiniLM で計算したものなので、MiniLM のときだけ読むときの代わりに使う。
テストやサンプルデータでは、決まった値を返す FixedEmbedder に差し替える。
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Protocol

PURPOSES = ("semantic", "query", "document")
DEFAULT_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
LEGACY_PROP = "embedding"   # 前の版（MiniLM）で保存したプロパティ


@dataclass(frozen=True)
class ModelSpec:
    short: str                                  # プロパティ名に付ける短い名前
    prefixes: dict[str, str] = field(default_factory=dict)   # purpose → 接頭辞（ないものは空文字）

    def prefix(self, purpose: str) -> str:
        if purpose not in PURPOSES:
            raise ValueError(f"purpose が不明: {purpose}（{' / '.join(PURPOSES)}）")
        return self.prefixes.get(purpose, "")


# Ruri v3 の接頭辞（https://huggingface.co/cl-nagoya/ruri-v3-310m のモデルカード）。
# 意味の近さ（対称）は空文字、検索の質問は「検索クエリ: 」、検索される文書は「検索文書: 」
_RURI = {"semantic": "", "query": "検索クエリ: ", "document": "検索文書: "}
MODELS: dict[str, ModelSpec] = {
    DEFAULT_MODEL: ModelSpec("minilm"),
    "cl-nagoya/ruri-v3-130m": ModelSpec("ruri130m", _RURI),
    "cl-nagoya/ruri-v3-310m": ModelSpec("ruri310m", _RURI),
}


def model_spec(model_name: str) -> ModelSpec:
    try:
        return MODELS[model_name]
    except KeyError:
        raise ValueError(f"使えない埋め込みモデル: {model_name}（{' / '.join(MODELS)}）") from None


def embedding_prop(model_name: str) -> str:
    """そのモデルの埋め込みを保存するプロパティ名（例 embedding_minilm）。MODELS にあるものだけ（Cypher に埋め込むため）。"""
    return f"embedding_{model_spec(model_name).short}"


def with_prefix(model_name: str, texts: list[str], purpose: str) -> list[str]:
    p = model_spec(model_name).prefix(purpose)
    return [p + t for t in texts]


class Embedder(Protocol):
    model_name: str

    def encode(self, texts: list[str], purpose: str = "semantic") -> list[list[float]]: ...


def cosine(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _load_sentence_transformer(model_name: str):
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(model_name, device="cpu")


class LocalEmbedder:
    def __init__(self, model_name: str = DEFAULT_MODEL, loader=None) -> None:
        model_spec(model_name)   # 使えないモデルは先に断る
        self.model_name = model_name
        self._loader = loader or _load_sentence_transformer
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                self._model = self._loader(self.model_name)
        return self._model

    def encode(self, texts: list[str], purpose: str = "semantic") -> list[list[float]]:
        if not texts:
            model_spec(self.model_name).prefix(purpose)
            return []
        vecs = self._load().encode(with_prefix(self.model_name, list(texts), purpose),
                                   normalize_embeddings=True, convert_to_numpy=True)
        return [[float(x) for x in v] for v in vecs]

    def embed(self, texts: list[str]) -> list[list[float]]:
        """前の版の呼び方（= encode(texts, "semantic")）。"""
        return self.encode(texts, "semantic")


class FixedEmbedder:
    """決まった値を返す埋め込み（テスト・サンプルデータ用）。接頭辞は付けない（purpose は確かめるだけ）。
    vectors にない文字列には、文字列ごとに決まった（ほかとほぼ直交する）ベクトルを返す。"""

    model_name = DEFAULT_MODEL

    def __init__(self, vectors: dict[str, list[float]] | None = None, dim: int = 64) -> None:
        self.vectors = dict(vectors or {})
        self.dim = dim

    def _fallback(self, text: str) -> list[float]:
        import hashlib
        h = hashlib.sha256(text.encode("utf-8")).digest()
        return [((h[i % len(h)] / 255.0) - 0.5) for i in range(self.dim)]

    def encode(self, texts: list[str], purpose: str = "semantic") -> list[list[float]]:
        if purpose not in PURPOSES:
            raise ValueError(f"purpose が不明: {purpose}")
        out = []
        for t in texts:
            v = self.vectors.get(t) or self._fallback(t)
            out.append(list(v) + [0.0] * (self.dim - len(v)) if len(v) < self.dim else list(v))
        return out

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts, "semantic")


def encode(embedder, texts: list[str], purpose: str = "semantic") -> list[list[float]]:
    """encode を持たない古い埋め込み（embed だけ）も受ける。"""
    if hasattr(embedder, "encode"):
        return embedder.encode(texts, purpose)
    return embedder.embed(texts)


_cache: dict[str, LocalEmbedder] = {}
_cache_lock = threading.Lock()


def get_embedder(model_name: str | None = None) -> LocalEmbedder:
    """モデルごとに1つ（読み込みは初めて encode したとき）。省くと config/meaning.json のモデル。"""
    if model_name is None:
        from .config import load_meaning_settings
        model_name = load_meaning_settings().embedding_model
    with _cache_lock:
        if model_name not in _cache:
            _cache[model_name] = LocalEmbedder(model_name)
        return _cache[model_name]
