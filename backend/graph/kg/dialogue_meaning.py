"""対話の記録を確定スキーマの知識グラフに書く（routers/dialogue.py から呼ぶ）。

  start_session  対話を始めたとき: 本棚を同期してから Session を作る
  add_utterance  発言を足したとき: 持ち主の発言は speaker="user"、LLM の発言は "system"
                 （ID は今のグラフの turnId と同じ。type は speech）
  end_session    対話を終えたとき

意味づけ（取り出し・確認・テーマの統合・拡張の提案）は graph/kg/meaning_service.py。
"""
from __future__ import annotations

from .sync import get_repository, sync_participant


def start_session(participant_id: str, session_id: str, db) -> None:
    """本棚を同期（User・本・所持・並びをそろえる）してから Session を作る。"""
    sync_participant(participant_id, db)
    get_repository().create_session(participant_id, session_id=session_id)


def add_utterance(session_id: str, turn_id: str, role: str, text: str) -> None:
    get_repository().add_utterance(session_id, "user" if role == "user" else "system", text, utterance_id=turn_id)


def end_session(session_id: str) -> None:
    get_repository().end_session(session_id)
