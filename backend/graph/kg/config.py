"""知識グラフの設定ファイルの読み込み。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WEIGHTS_PATH = Path(__file__).resolve().parents[2] / "config" / "question_weights.json"


@dataclass(frozen=True)
class QuestionWeights:
    """説明可能度 = 同じ著者の数×author ＋ 同じ件名の数×subject ＋ 同じシリーズの数×series"""
    author: float = 3.0
    subject: float = 2.0
    series: float = 3.0


def load_question_weights(path: str | os.PathLike | None = None) -> QuestionWeights:
    """設定ファイル（既定は backend/config/question_weights.json。環境変数 KG_QUESTION_WEIGHTS で変更可）。"""
    p = Path(path or os.environ.get("KG_QUESTION_WEIGHTS") or DEFAULT_WEIGHTS_PATH)
    data = json.loads(p.read_text(encoding="utf-8"))
    return QuestionWeights(**{k: float(data[k]) for k in ("author", "subject", "series") if k in data})
