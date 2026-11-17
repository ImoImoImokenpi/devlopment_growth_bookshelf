"""推薦 API（確定スキーマの知識グラフ。graph/kg/recommender.py）。docs/system_definition.md 第4部（改訂版）。

  POST /recommendations/generate         段階A〜C で推薦を作り、起点の本の右隣に配置する（段階D）
  GET  /recommendations/pending          本棚にある推薦の本の理由（理由のカード用。本棚の行 id つき）
  GET  /recommendations/runs[?user_id=]  研究者用: 推薦の記録の一覧（/runs/users・/runs/{id}・/{id}/run も）

配置（4.5）: 仮置きはしない。推薦した本は、すぐに持ち主の本棚の本になる。
  - 起点の本の右隣に置く。行に空きがなければ1行の冊数を1つ増やす（ほかの段の本は動かさない）
  - 読了状態は unread、acquired_via = recommendation（read_status.py。read_status_log にも残る）
  - 今のアプリのグラフと確定スキーマの知識グラフに、その場で写す
  - 画面では「新」の札を付け（次の対話が終わるまで）、本を選ぶと理由のカードを出す（理由を見るだけ）
  - 読み終える（read）までは、対話・意味づけ・拡張の提案の材料にしない（反応しない）
  - 持ち主があとで外したときは、ふつうの本と同じに扱う（推薦への反応は記録しない）
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from database import get_db
from graph.kg.errors import KgError, NotFoundError
from graph.kg.llm_json import LLMOutputError
from graph.kg.recommender import RecommendError
from models import RegisteredBook, ShelfLayout
from participant import resolve_participant_id
from shelf_period import PRESENT
from utils.llm_modes import LLMDisabledError

router = APIRouter(prefix="/recommendations", tags=["recommendations"])
logger = logging.getLogger(__name__)

_recommender = None


def get_recommender():
    global _recommender
    if _recommender is None:
        from graph.kg.recommender import Recommender
        from graph.kg.sync import get_repository
        from utils.llm_provider import get_llm_client
        _recommender = Recommender(get_repository(), get_llm_client())
    return _recommender


def _repo():
    return get_recommender().repo


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LLMDisabledError:
        raise HTTPException(status_code=503, detail="LLM は停止中です（LLM_MODE=off）")
    except LLMOutputError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except RecommendError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (KgError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))



def _sync_kg(db: Session, participant_id: str) -> None:
    """推薦の前に、確定スキーマの知識グラフを今の本棚に合わせる（所持・並びが古いと除外を誤る）。"""
    from graph.kg.sync import sync_participant
    sync_participant(participant_id, db)


def _register(db: Session, book, participant_id: str, cover: str | None) -> RegisteredBook:
    from routers.recommend import _ensure_registered
    year = None
    if book.pub_date is not None:
        y = str(book.pub_date)[:4]
        year = int(y) if y.isdigit() else None
    picked = {"isbn": book.isbn, "title": book.title,
              "authors": [a.person.name for a in book.authors],
              "publisher": book.publisher.name if book.publisher else None,
              "published_year": year, "ndc": book.ndc.code if book.ndc else None,
              "pages": book.pages, "cover": cover}
    return _ensure_registered(db, picked, None, participant_id)


def _place(db: Session, participant_id: str, reg: RegisteredBook, rec: dict):
    """推薦の本を起点の本の右隣に置き、持ち主の本にする（unread・acquired_via = recommendation）。"""
    from graph.main_kg.neo4j_crud import add_book_with_meaning
    from routers.recommend import _insert_into_shelf
    import read_status as rs

    row, beside = _insert_into_shelf(db, participant_id, reg, rec["anchor_isbn"], "right", widen_first=True)
    row.recommendation_id = rec["id"]
    row.provisional = False
    db.flush()
    rs.set_status(db, participant_id, [row], rs.UNREAD, acquired_via=rs.RECOMMENDATION)
    try:
        add_book_with_meaning(reg, participant_id=participant_id)   # 今のアプリのグラフ
    except Exception as e:  # noqa: BLE001 - 今のグラフに写せなくても、本棚と確定スキーマには置く
        logger.warning("推薦の本を今のグラフに写せませんでした %s: %s", reg.isbn, e)
    return row, beside


def _reflect(db: Session, participant_id: str) -> None:
    """配置した本を知識グラフにすぐ写す（今のグラフの並びと、確定スキーマの所持・配置・読了状態）。"""
    from routers.bookshelf import _sync_chain_from_db
    _sync_chain_from_db(db, participant_id)
    _sync_kg(db, participant_id)


@router.get("/progress/{progress_id}")
def progress_of(progress_id: str):
    """推薦の進み具合（画面の「本を探し中」の札。pct・next・label・basis_isbns）。"""
    from graph.recommendation import progress
    return progress.get(progress_id) or {}


@router.post("/generate")
async def generate(progress_id: str | None = None, db: Session = Depends(get_db),
                   participant_id: str = Depends(resolve_participant_id)):
    """推薦を作り、起点の本の右隣に配置する。検証を通った推薦だけが返る（0件のこともある）。
    progress_id を付けると、そのあいだ GET /recommendations/progress/{progress_id} で進み具合を読める。"""
    from graph.recommendation import progress
    from routers.search import fetch_cover

    def report(pct, nxt, label, **extra):
        progress.report_pct(progress_id, pct, nxt, label, **extra)

    report(2, 8, "本棚を知識グラフに合わせています")
    await run_in_threadpool(_call, _sync_kg, db, participant_id)
    recs = await run_in_threadpool(_call, get_recommender().recommend, participant_id, report)
    placed = []
    # 起点の右隣に順に差し込むので、下位から置く（1位が起点のすぐ右に来る）
    for r in reversed(recs):
        cover = None
        try:
            cover = await fetch_cover(r["isbn"])
        except Exception as e:  # noqa: BLE001 - 表紙がなくても置ける
            logger.info("表紙を取れませんでした %s: %s", r["isbn"], e)
        reg = _register(db, r["book"], participant_id, cover)
        row, beside = _place(db, participant_id, reg, r)
        db.commit()
        placed.append({k: v for k, v in r.items() if k != "book"} | {
            "layout_id": row.id, "cover": reg.cover, "beside_anchor": beside})
    if placed:
        await run_in_threadpool(_reflect, db, participant_id)
    return {"recommendations": placed[::-1]}


# ------------------------------------------------------------ 研究者用: 推薦の記録（/research/recommendations）
@router.get("/runs/users")
def run_users():
    """推薦の記録がある利用者の一覧。"""
    return {"users": _call(_repo().recommendation_run_users)}


@router.get("/runs")
def runs(user_id: str | None = None, limit: int = 50, include_practice: bool = False,
         participant_id: str = Depends(resolve_participant_id)):
    """推薦の記録の一覧（新しい順）。user_id を省くと、今開いている本棚の利用者。
    実験を始めた利用者は、開始より後の記録だけ（include_practice=true で練習の記録も）。"""
    uid = user_id or participant_id
    start = _call(_repo().experiment_started_at, uid)
    since = None if include_practice else start
    return {"user_id": uid, "experiment_started_at": start,
            "runs": _call(_repo().list_recommendation_runs, uid, limit, since)}


@router.get("/runs/{run_id}")
def run_detail(run_id: str):
    """推薦の記録1件: 段階A〜C の trace（起点・候補と得点・LLM の提案と検証）と、その回の推薦と反応。"""
    import json
    run = _call(_repo().get_recommendation_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="推薦の記録がありません")
    run["trace"] = json.loads(run["trace"] or "{}")
    return run


@router.get("/{recommendation_id}/run")
def run_of(recommendation_id: str):
    """推薦1件が、どの回の記録に入っているか。"""
    rid = _call(_repo().recommendation_run_of, recommendation_id)
    if rid is None:
        raise HTTPException(status_code=404, detail="この推薦の記録はありません")
    return {"run_id": rid}


@router.get("/pending")
def pending(db: Session = Depends(get_db), participant_id: str = Depends(resolve_participant_id)):
    """本棚にある推薦の本の理由（理由・起点の本・link_type・内容紹介の該当部分・本棚の行 id）。"""
    rows = {r.recommendation_id: r for r in db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.recommendation_id.isnot(None))}
    recs = _call(_repo().recommendations_by_ids, participant_id, list(rows))
    out = []
    for r in recs:
        out.append({**r, "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                    "layout_id": rows[r["id"]].id})
    return {"recommendations": out}
