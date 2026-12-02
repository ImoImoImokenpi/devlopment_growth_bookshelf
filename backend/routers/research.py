"""研究者用 API（研究者用ページ /research/recommendations から使う）。

  GET  /research/users              利用者の一覧（実験条件・実験開始の時刻・開始後の推薦の記録の数）
  GET  /research/participants       本棚の画面で切り替えられる利用者（本棚を持つ持ち主）の一覧
  POST /research/participants       利用者を新しく加える（最初の本棚だけをつくる）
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
import re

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


# ============================================================
# 利用者の切り替え（本棚の画面の見出し。合言葉を入れた研究者だけが使う）
# ============================================================
# 2つ目以降の本棚のスコープID（P00-S2 など）。持ち主のIDとしては使えない（ほかの人の本棚と混ざる）
_SHELF_SCOPE = re.compile(r".+-S\d+$")


def _participants(db: Session) -> list[dict]:
    """本棚を持つ持ち主の一覧。本棚の表（Bookshelf）にいる人と、本棚の表ができる前から
    並びだけがある人（ShelfLayout の、本棚のスコープIDではないID）を合わせる。"""
    from sqlalchemy import func

    from models import Bookshelf, ShelfLayout
    from shelf_period import PRESENT

    shelves = db.query(Bookshelf).order_by(Bookshelf.sort_order, Bookshelf.id).all()
    owner_of = {s.scope_id: s.participant_id for s in shelves}
    counts = dict(
        db.query(ShelfLayout.participant_id, func.count(ShelfLayout.id))
        .filter(ShelfLayout.period == PRESENT, ShelfLayout.provisional.isnot(True))
        .group_by(ShelfLayout.participant_id)
        .all()
    )
    people: dict[str, dict] = {}

    def person(pid: str) -> dict:
        return people.setdefault(pid, {"participant_id": pid, "shelves": [], "book_count": 0})

    for s in shelves:
        person(s.participant_id)["shelves"].append(
            {"scope_id": s.scope_id, "name": s.name, "is_trial": bool(s.is_trial),
             "book_count": counts.get(s.scope_id, 0)})
    for scope, n in counts.items():
        owner = owner_of.get(scope)
        if owner is None:
            if _SHELF_SCOPE.match(scope):
                continue   # 本棚の表にない2つ目以降の本棚（消した本棚の残り）は数えない
            owner = scope
        person(owner)["book_count"] += n
    return sorted(people.values(), key=lambda p: p["participant_id"])


@router.get("/participants")
def list_participants(db: Session = Depends(get_db)):
    return {"participants": _participants(db)}


class NewParticipant(BaseModel):
    participant_id: str


@router.post("/participants")
def add_participant(body: NewParticipant, db: Session = Depends(get_db)):
    """利用者を加える。最初の本棚（スコープID = 利用者のID）だけをつくる。知識グラフの利用者は、
    本を並べたときなどに今までどおりつくられる。"""
    from participant import is_valid_participant_id
    from routers.shelves import _ensure_default

    pid = (body.participant_id or "").strip().upper()   # p05 と P05 が別の人にならないように
    if not is_valid_participant_id(pid):
        raise HTTPException(status_code=400, detail="利用者のIDは英数字・ハイフン・アンダースコア32文字以内にしてください")
    if _SHELF_SCOPE.match(pid):
        raise HTTPException(status_code=400, detail="「-S数字」で終わるIDは本棚のIDと紛れるので使えません")
    if any(p["participant_id"] == pid for p in _participants(db)):
        raise HTTPException(status_code=409, detail=f"{pid} はもういます")
    _ensure_default(db, pid)
    logger.info("利用者を加えました %s", pid)
    return next(p for p in _participants(db) if p["participant_id"] == pid)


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
