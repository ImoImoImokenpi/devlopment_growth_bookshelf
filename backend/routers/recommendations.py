"""推薦 API（確定スキーマの知識グラフ。graph/kg/recommender.py）。設計書 第5章。

  POST /recommendations/generate         段階A〜C で推薦を作り、起点の本の右隣に仮置きする（段階D）
  GET  /recommendations/pending          仮置き中の推薦（理由つき）
  POST /recommendations/{id}/accept      「棚に加える」: 所持にし（read_status = unread・acquired_via = recommendation）、
                                         起点の本との組（別の場所に置いたあとなら、新しい場所の左隣・この本・右隣）を
                                         次の問いの候補（placement）にする
  POST /recommendations/{id}/reject      「いらない」: 本棚から外し、次からの推薦に出さない。経路を rejected_paths に残す
  GET  /recommendations/runs[?user_id=]  研究者用: 推薦の記録の一覧（/runs/users・/runs/{id}・/{id}/run も）
  別の場所に置く: 仮置きの本をドラッグして並べ替えを保存すると（/bookshelf/sync-layout）、
                  record_moved_provisional が置いた場所を記録する。ドラッグしただけでは本棚の本にしない
                  （第4部 改訂版 4.6）。画面はもう一度カードを出し、「棚に加える／いらない」を選んでもらう

仮置きは本棚（SQLite の ShelfLayout）の provisional=True の行。持ち主の本ではないので、
知識グラフ（今のアプリのグラフ・確定スキーマ）・対話・評価の並びには含めない。
評価（興味・納得）は質問紙で別にとるので、ここでは反応（accepted / rejected / moved）だけを記録する。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from database import get_db
from graph.kg.errors import KgError, NotFoundError
from graph.kg.llm_json import LLMOutputError
from graph.kg.models import ResponseIn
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


@router.get("/progress/{progress_id}")
def progress_of(progress_id: str):
    """推薦の進み具合（画面の「本を探し中」の札。pct・next・label・basis_isbns）。"""
    from graph.recommendation import progress
    return progress.get(progress_id) or {}


@router.post("/generate")
async def generate(progress_id: str | None = None, db: Session = Depends(get_db),
                   participant_id: str = Depends(resolve_participant_id)):
    """推薦を作り、起点の本の右隣に仮置きする。検証を通った推薦だけが返る（0件のこともある）。
    progress_id を付けると、そのあいだ GET /recommendations/progress/{progress_id} で進み具合を読める。"""
    from graph.recommendation import progress
    from routers.recommend import _insert_into_shelf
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
        row, beside = _insert_into_shelf(db, participant_id, reg, r["anchor_isbn"], "right")
        row.provisional = True
        row.recommendation_id = r["id"]
        db.commit()
        placed.append({k: v for k, v in r.items() if k != "book"} | {
            "layout_id": row.id, "cover": reg.cover, "beside_anchor": beside})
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
    recs = _call(_repo().pending_recommendations, participant_id)
    rows = {r.recommendation_id: r for r in db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.provisional.is_(True))}
    out = []
    for r in recs:
        row = rows.get(r["id"])
        if row is None:
            continue   # 本棚から消えている（ほかの経路で外された）
        out.append({**r, "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                    "layout_id": row.id})
    return {"recommendations": out}


def _provisional_row(db: Session, participant_id: str, recommendation_id: str) -> ShelfLayout:
    rec = _call(_repo().get_recommendation, recommendation_id)
    if rec is None or rec["user_id"] != participant_id:
        raise HTTPException(status_code=404, detail="この本棚の推薦ではありません")
    if rec["response"]:
        raise HTTPException(status_code=409, detail="この推薦にはもう答えています")
    if rec.get("withdrawn_at"):
        raise HTTPException(status_code=409, detail="この推薦は実験の開始で取り下げられています")
    row = db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.recommendation_id == recommendation_id, ShelfLayout.provisional.is_(True)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="仮置きの本が本棚にありません")
    return row


def _neighbors(db: Session, participant_id: str, row: ShelfLayout) -> list[str]:
    """本棚でその行の左隣・この本・右隣（仮置きの本は除く）。"""
    same = db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.shelf_index == row.shelf_index).all()
    left = max((r for r in same if r.order_index < row.order_index), key=lambda r: r.order_index, default=None)
    right = min((r for r in same if r.order_index > row.order_index), key=lambda r: r.order_index, default=None)
    return [x.isbn for x in (left,) if x and not x.provisional] + [row.isbn] +            [x.isbn for x in (right,) if x and not x.provisional]


def _settle(db: Session, participant_id: str, row: ShelfLayout, response: str, cue_isbns: list[str],
            background_tasks: BackgroundTasks, cue_source: str = "accepted") -> None:
    """仮置きの本を持ち主の本にする（accepted）。反応を記録し、次の問いの候補（placement）を残す。
    推薦から入れた本は読んでない本なので、次の対話の問いは期待をたずねる形になる。"""
    from graph.main_kg.neo4j_crud import add_book_with_meaning
    from graph.main_kg.summarize import schedule_summaries

    import read_status as rs
    reg = db.query(RegisteredBook).filter(RegisteredBook.isbn == row.isbn).first()
    if reg is not None:
        add_book_with_meaning(reg, participant_id=participant_id)   # 今のアプリのグラフ（対話の材料）
    row.provisional = False
    db.flush()
    # 推薦から入れた本は、必ず「読んでない」で入る（4.0）
    rs.set_status(db, participant_id, [row], rs.UNREAD, acquired_via=rs.RECOMMENDATION)
    _call(_repo().record_response, row.recommendation_id, ResponseIn(response=response))
    try:
        _repo().create_question_cue(participant_id, "placement", cue_isbns, recommendation_id=row.recommendation_id,
                                    source=cue_source)
    except Exception as e:  # noqa: BLE001 - 問いの候補が残らなくても、本は棚に加わる
        logger.warning("次の問いの候補を残せませんでした %s: %s", row.recommendation_id, e)
    schedule_summaries(background_tasks, [row.isbn])


def _after_settle(db: Session, participant_id: str, background_tasks: BackgroundTasks) -> None:
    from graph.kg.sync import sync_in_background
    from routers.bookshelf import _sync_chain_from_db
    _sync_chain_from_db(db, participant_id)
    background_tasks.add_task(sync_in_background, participant_id)


@router.post("/{recommendation_id}/accept")
def accept(recommendation_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db),
           participant_id: str = Depends(resolve_participant_id)):
    """「棚に加える」。起点の本（ANCHORED_AT）とこの本の組を、次の問いの候補にする。
    別の場所に置いたあと（moved_at あり）なら、今の場所の左隣・この本・右隣を問いの候補にする。"""
    row = _provisional_row(db, participant_id, recommendation_id)
    rec = _repo().get_recommendation(recommendation_id)
    if rec.get("moved_at"):
        cue, source = _neighbors(db, participant_id, row), "moved"
    else:
        cue, source = [i for i in (rec["anchor_isbn"], row.isbn) if i], "accepted"
    _settle(db, participant_id, row, "accepted", cue, background_tasks, cue_source=source)
    db.commit()
    _after_settle(db, participant_id, background_tasks)
    return {"status": "accepted", "isbn": row.isbn}


@router.post("/{recommendation_id}/reject")
def reject(recommendation_id: str, db: Session = Depends(get_db),
           participant_id: str = Depends(resolve_participant_id)):
    """「いらない」。本棚から外し、反応を記録する（次からの推薦では除外される）。"""
    row = _provisional_row(db, participant_id, recommendation_id)
    isbn = row.isbn
    db.delete(row)
    db.commit()
    _call(_repo().record_response, recommendation_id, ResponseIn(response="rejected"))
    return {"status": "rejected", "isbn": isbn}


def reject_removed_provisional(participant_id: str, row: ShelfLayout) -> None:
    """仮置きの本を、本棚の「外す」で外したとき（/bookshelf/remove-book）。「いらない」と同じに扱う。"""
    try:
        rec = _repo().get_recommendation(row.recommendation_id)
        if rec and not rec["response"]:
            _repo().record_response(row.recommendation_id, ResponseIn(response="rejected"))
    except Exception as e:  # noqa: BLE001
        logger.warning("仮置きの本を外したことを記録できませんでした %s: %s", row.recommendation_id, e)


def record_moved_provisional(db: Session, participant_id: str, layout: list,
                             moved_isbns: list[str] | None = None) -> list[str]:
    """並べ替えの保存（/bookshelf/sync-layout）から呼ぶ。持ち主がドラッグして別の場所に動かした仮置きの本の
    場所（左隣・右隣）を推薦に記録する。ドラッグしただけでは本棚の本にしない（仮置きのまま。第4部 改訂版 4.6）。
    layout は保存前に読む（行の位置がまだ変わっていないうちに、動いたかを確かめる）。動かした推薦の id を返す
    （画面はその推薦のカードをもう一度出し、「棚に加える／いらない」を選んでもらう）。"""
    moved = set(moved_isbns or [])
    rows = {r.id: r for r in db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.provisional.is_(True))}
    if not rows:
        return []
    by_cell = {(p.shelf_index, p.order_index): p for p in layout}
    isbn_of = {r.id: r.isbn for r in db.query(ShelfLayout.id, ShelfLayout.isbn).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT)}
    out = []
    for p in layout:
        row = rows.get(p.id)
        if row is None or row.isbn not in moved:
            continue
        if (row.shelf_index, row.order_index) == (p.shelf_index, p.order_index):
            continue
        left = by_cell.get((p.shelf_index, p.order_index - 1))
        right = by_cell.get((p.shelf_index, p.order_index + 1))
        neighbors = [isbn_of[x.id] for x in (left, right) if x and x.id in isbn_of and x.id not in rows]
        try:
            rec = _repo().get_recommendation(row.recommendation_id)
            if rec is None or rec["response"] or rec.get("withdrawn_at"):
                continue
            _repo().record_moved(row.recommendation_id, neighbors)
            out.append(row.recommendation_id)
        except Exception as e:  # noqa: BLE001 - 記録できなくても並べ替えは保存する
            logger.warning("動かした仮置きの本の場所を記録できませんでした %s: %s", row.recommendation_id, e)
    return out


# 古い名前（呼び出し側の互換のため）
def settle_moved_provisional(db: Session, participant_id: str, layout: list, background_tasks: BackgroundTasks,
                             moved_isbns: list[str] | None = None) -> list[str]:
    return record_moved_provisional(db, participant_id, layout, moved_isbns)
