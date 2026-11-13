"""評価用の記録を確かめる API（画面からは使わない。研究者が中身を見るため）。
まとめて書き出すときは scripts/export_evaluation.py。"""
from fastapi import APIRouter, Depends, HTTPException

from graph.evaluation.snapshot import collect_state, list_sessions, session_evaluation
from graph.evaluation.metrics import snapshot_metrics
from graph.evaluation.timeline import growth_timeline
from participant import resolve_participant_id

router = APIRouter(prefix="/evaluation", tags=["evaluation"])


@router.get("/sessions")
def evaluation_sessions(include_trial: bool = False, participant_id: str = Depends(resolve_participant_id)):
    """今の本棚の対話ごとの評価（対話の中の数・前後の指標・前後の差）。
    試しの対話（試し用の本棚・LLM が mock / off）は、include_trial=true のときだけ入れる。"""
    evals = [session_evaluation(pid, sid) for pid, sid in list_sessions(participant_id)]
    return evals if include_trial else [e for e in evals if not e["is_trial"]]


@router.get("/sessions/{session_id}")
def evaluation_session(session_id: str, participant_id: str = Depends(resolve_participant_id)):
    ev = session_evaluation(participant_id, session_id)
    if not ev.get("session_id"):
        raise HTTPException(status_code=404, detail="対話が見つかりません")
    return ev


@router.get("/now")
def evaluation_now(participant_id: str = Depends(resolve_participant_id)):
    """今の本棚の指標（記録はしない）。"""
    return snapshot_metrics(collect_state(participant_id))


@router.get("/timeline")
def evaluation_timeline(participant_id: str = Depends(resolve_participant_id)):
    """本棚の育ちの振り返り（画面の「育ちを見る」）。対話の前後の記録と「いま」を古い順に。"""
    return growth_timeline(participant_id)
