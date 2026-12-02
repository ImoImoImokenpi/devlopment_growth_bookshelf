"""研究者用の API を参加者から守る（docs/育つ本棚_実装定義_2026-11-19.md 付録「守ること」）。

研究者用の API（推薦の記録・実験の開始など）は、ほかの参加者の発話や推薦の中身を返すので、
ヘッダ X-Research-Key が環境変数 RESEARCH_KEY と一致するときだけ受け付ける。
RESEARCH_KEY が設定されていなければ、研究者用の API はすべて閉じる（503）。
研究者用ページ（/research/recommendations）は、最初に合言葉を入力させ、このヘッダを付けて呼ぶ。
"""
from __future__ import annotations

import hmac
import os
from urllib.parse import unquote

from fastapi import Header, HTTPException

HEADER = "X-Research-Key"


def require_researcher(x_research_key: str | None = Header(default=None)) -> None:
    """ヘッダの値は URL エンコードされている（HTTP ヘッダには日本語を入れられないため。研究者用ページが encodeURIComponent
    で送る）。戻してから比べる。エンコードしていない英数字の合言葉は、戻しても同じなのでそのまま通る。"""
    key = os.environ.get("RESEARCH_KEY") or ""
    if not key:
        raise HTTPException(status_code=503, detail="研究者用の合言葉（環境変数 RESEARCH_KEY）が設定されていません")
    given = unquote(x_research_key or "")
    if not given or not hmac.compare_digest(given.encode("utf-8"), key.encode("utf-8")):
        raise HTTPException(status_code=403, detail="研究者用の合言葉が違います")
