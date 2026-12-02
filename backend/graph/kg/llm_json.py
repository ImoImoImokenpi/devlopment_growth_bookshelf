"""LLM に JSON だけを出させ、プログラム側でスキーマ検証する。不正なら出し直させる（既定は最大2回）。

llm は今のアプリの LLM クライアント（utils/llm_provider.py の get_llm_client。Claude・モック）と同じ形:
    llm.chat(system_blocks, messages, max_tokens=..., json_schema=...) -> str
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


class LLMOutputError(RuntimeError):
    """出し直しても LLM の出力がスキーマに合わなかった。"""


def usable_temperature(llm, wanted: float = 0.0) -> float | None:
    """温度を指定できる LLM なら wanted、指定できない LLM（思考が常に有効なモデルなど）なら None（既定のまま）。
    LLM クライアントの supports_temperature で決める（4.3。使った値は FitJudgment.temperature に残す）。"""
    return wanted if getattr(llm, "supports_temperature", False) else None


def _parse(raw: str) -> Any:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", raw or "", flags=re.S)
        if not m:
            raise ValueError("JSON が見つかりません")
        return json.loads(m.group(0))


def call_json(llm, system_blocks: list[str], messages: list[dict], model: type[T], *,
              json_schema: dict, max_tokens: int = 1000, retries: int = 2,
              check: Callable[[T], None] | None = None, temperature: float | None = None) -> T:
    """JSON を出させて model（Pydantic）で検証する。check は内容の検証（不正なら ValueError を投げる）。
    不正なら、何が違ったかを伝えて最大 retries 回出し直させる。
    temperature は、渡したときだけ LLM に送る（指定できないモデルには usable_temperature で None にしておく）。"""
    msgs = list(messages)
    last_error = ""
    extra = {} if temperature is None else {"temperature": temperature}
    for attempt in range(retries + 1):
        raw = llm.chat(system_blocks, msgs, max_tokens=max_tokens, json_schema=json_schema, **extra)
        try:
            data = model.model_validate(_parse(raw))
            if check:
                check(data)
            return data
        except (ValueError, ValidationError) as e:
            last_error = str(e)[:500]
            logger.info("LLM の出力が不正なので出し直させます（%d回目）: %s", attempt + 1, last_error)
            msgs = list(messages) + [
                {"role": "assistant", "content": raw if isinstance(raw, str) else str(raw)},
                {"role": "user", "content": f"（前の出力は決まりに合いませんでした: {last_error}。"
                                            "決まりに合う JSON だけを出し直してください）"},
            ]
    raise LLMOutputError(f"LLM の出力が決まりに合いませんでした: {last_error}")
