"""研究者用 API（研究者用ページ /research/recommendations から使う）。

  GET  /research/users              利用者の一覧（実験条件・実験開始の時刻・開始後の推薦の記録の数）
  POST /research/experiment/start   この利用者の実験を今から始める（何も削除しない）

「実験を始める」と、練習で付いた履歴に影響されずに、実験の状況を何度でも再現できる:
  - 確定スキーマの知識グラフ（graph/kg/repository.py の start_experiment）:
      今の並びを開始時刻からの最初の配置として記録し直す（それまでの並びは開始時刻で終わった履歴になる）。
      練習の意味づけを開始時刻で終える。答えていない推薦を取り下げ、使っていない次の問いの候補を使ったことにする
  - 本棚（SQLite）: 仮置きの本（まだ答えていない推薦）を外す
  - 今のアプリのグラフ（graph/dialogue/store.py）: 開始時刻を記録し、前回の対話からの移動を空にする。
      対話の材料（これまでの意味づけ・これまでの対話・前回からの変化）は、開始より後のものだけになる
  研究者用ページの推薦の記録も、開始より後のものだけを出す（「練習も表示」で全部）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db

from researcher import require_researcher

# 研究者用: ヘッダ X-Research-Key が環境変数 RESEARCH_KEY と一致するときだけ受け付ける（researcher.py）
router = APIRouter(prefix="/research", tags=["research"], dependencies=[Depends(require_researcher)])
logger = logging.getLogger(__name__)


def _repo():
    from routers.recommendations import _repo as repo
    return repo()


@router.get("/users")
def users():
    return {"users": _repo().list_users()}


class StartRequest(BaseModel):
    user_id: str


@router.post("/experiment/start")
def start_experiment(body: StartRequest, db: Session = Depends(get_db)):
    from graph.dialogue.store import mark_experiment_start
    from graph.kg.errors import NotFoundError
    from graph.kg.repository import utc_now
    from graph.kg.sync import sync_participant
    from models import ShelfLayout
    from shelf_period import PRESENT

    uid = body.user_id
    at = utc_now()
    # 仮置きの本は持ち主の本ではないので、本棚から外す（推薦は知識グラフ側で取り下げる）
    removed = (db.query(ShelfLayout)
               .filter(ShelfLayout.participant_id == uid, ShelfLayout.period == PRESENT,
                       ShelfLayout.provisional.is_(True))
               .delete(synchronize_session=False))
    db.commit()
    # 確定スキーマの知識グラフを今の本棚に合わせてから、開始時刻を記録する
    try:
        sync_participant(uid, db)
        result = _repo().start_experiment(uid, at=at)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    mark_experiment_start(uid, at)
    _repo().log_event({"user_id": uid, "action": "experiment_start", "detail": str(result)}, at=at)
    logger.info("実験を始めました %s: %s", uid, result)
    return {**result, "provisional_removed": removed}
