"""推薦 API（確定スキーマの知識グラフ。graph/kg/recommender.py）。docs/system_definition.md 第4部（改訂版）。

  POST /recommendations/generate         段階A〜C で推薦を作る（proposed。裏で baseline などの3条件も。4.7）
  POST /recommendations/{id}/present     1冊を起点の本の右隣に配置して見せる（段階D。display_order・presented_at）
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

import asyncio
import logging

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.orm import Session

from database import get_db
from graph.kg.errors import KgError, NotFoundError
from graph.kg.llm_json import LLMOutputError
from graph.kg.recommender import RecommendError
from models import RegisteredBook, ShelfLayout
from participant import resolve_participant_id
from researcher import require_researcher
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
        _recommender = Recommender(get_repository(), get_llm_client(), cover=_cover_from_thread,
                                   patterns=_shelf_patterns)
    return _recommender


_main_loop: asyncio.AbstractEventLoop | None = None   # /generate が覚えるアプリのイベントループ


def _shelf_patterns(user_id: str) -> list[dict]:
    """今の本棚の並び方の型（型による探し方。graph/kg/dialogue_plan.find_patterns）。"""
    from graph.kg.dialogue_plan import find_patterns
    from graph.kg.sync import get_repository
    from routers.dialogue import shelf_colors
    repo = get_repository()
    isbns = [b["isbn"] for b in repo.shelf_books(user_id) if b["tier"] is not None]
    return find_patterns(repo, user_id, colors=shelf_colors(isbns) if isbns else {})


def _cover_from_thread(isbn: str) -> str | None:
    """推薦（どのスレッドで動いていても。並行に動かすスレッドを含む）から表紙を確かめる。
    /generate で覚えたアプリのイベントループで fetch_cover を動かし、結果を待つ。
    ループを覚えていない（スクリプトなど）・ループのスレッドから呼ばれたときは確かめず、表紙ありとして扱う（"unchecked"）。"""
    from routers.search import fetch_cover
    loop = _main_loop
    if loop is None or loop.is_closed():
        return "unchecked"
    try:
        if asyncio.get_running_loop() is loop:
            return "unchecked"
    except RuntimeError:
        pass
    return asyncio.run_coroutine_threadsafe(fetch_cover(isbn), loop).result(timeout=120)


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


HIDDEN_CONDITIONS = ("baseline", "no_facets", "no_content_check")


def _asked_isbns(session_id: str | None) -> set[str] | None:
    """その対話で問いかけたきっかけ（Cue）の焦点に入った本（baseline の起点をそろえる。4.7）。対話がなければ None（限らない）。
    読んだ本に限るのは recommender 側（baseline は読んだ本の書誌ノードだけを起点にする）。"""
    if not session_id:
        return None
    return {i for c in _repo().cues(session_id) if c.status in ("asked", "closed", "answered")
            for i in (c.focal_isbns or c.isbns)}


def _detail(isbn: str) -> dict:
    """推薦の本の詳細（理由の前に見せる。著者・出版者・出版年・ページ数・件名・シリーズ）。読めなければ空。"""
    try:
        d = _repo().get_book_detail(isbn)
    except Exception as e:  # noqa: BLE001
        logger.info("推薦の本の詳細を読めませんでした %s: %s", isbn, e)
        d = None
    if d is None:
        return {}
    return {"authors": [c.name for c in d.creators if c.role == "author"],
            "contributors": [{"name": c.name, "role": c.role} for c in d.creators if c.role != "author"],
            "publisher": d.publisher, "pub_date": str(d.pub_date) if d.pub_date else None, "pages": d.pages,
            "subjects": [x.label for x in d.subjects],
            "series": ({"title": d.series_title, "ordinal": d.series_ordinal} if d.series_title else None)}


def _shown_list(db: Session, participant_id: str, session_id: str) -> list[dict]:
    """その対話のあとに作った、見せる推薦（順位の順）。配置したものは本棚の行 id つき。"""
    rows = {r.recommendation_id: r.id for r in db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.recommendation_id.isnot(None))}
    out = []
    for r in _repo().session_recommendations(session_id):
        out.append({**r, **_detail(r["isbn"]),
                    "presented_at": r["presented_at"].isoformat() if r.get("presented_at") else None,
                    "layout_id": rows.get(r["id"])})
    return out


def make_hidden_conditions(participant_id: str, batch_id: str, session_id: str | None,
                           seed_isbns: set[str] | None) -> None:
    """推薦手法の評価のために、同じ時点・同じ本棚・同じ除外の決まりで裏の3条件を作る（shown = false。4.7）。
    本棚には置かず、画面にも出さない。NDL と内容紹介の結果は proposed と使い回す。"""
    for cond in HIDDEN_CONDITIONS:
        try:
            get_recommender().recommend(participant_id, condition=cond, shown=False, batch_id=batch_id,
                                        session_id=session_id,
                                        seed_isbns=seed_isbns if cond == "baseline" else None)
        except Exception as e:  # noqa: BLE001 - 記録は RecommendationRun に残る。ほかの条件は続ける
            logger.info("裏の条件 %s の推薦を作れませんでした %s: %s", cond, participant_id, e)


@router.post("/generate")
async def generate(background_tasks: BackgroundTasks, progress_id: str | None = None, session_id: str | None = None,
                   db: Session = Depends(get_db), participant_id: str = Depends(resolve_participant_id)):
    """推薦を作る（まだ配置しない。見せるときに POST /recommendations/{id}/present で1冊ずつ置く。4.5）。
    proposed（shown = true）を作って返し、裏の3条件（shown = false）をバックグラウンドで作る。
    同じ対話（session_id）ではもう一度作らず、前に作った推薦を返す。
    experience の意味づけがなければ no_seeds の回を残して 0冊を返す（画面は UI の評価の案内に進む）。"""
    from graph.recommendation import progress
    from routers.search import fetch_cover

    global _main_loop
    _main_loop = asyncio.get_running_loop()   # 推薦のスレッドから表紙を確かめるため

    if session_id:
        runs = await run_in_threadpool(_call, _repo().session_runs, session_id)
        if any(r["shown"] for r in runs):
            return {"recommendations": _shown_list(db, participant_id, session_id), "reused": True}

    def report(pct, nxt, label, **extra):
        progress.report_pct(progress_id, pct, nxt, label, **extra)

    report(2, 8, "本棚を知識グラフに合わせています")
    await run_in_threadpool(_call, _sync_kg, db, participant_id)
    batch_id = str(uuid.uuid4())
    seed_isbns = await run_in_threadpool(_asked_isbns, session_id)
    # 確かめたばかりの意味づけの観点の生成と、推薦の先回りが裏で動いていれば、終わるのを待つ（4.9）。
    # 待たずに始めると、最後の意味づけの観点が入らず、先回りと同じ NDL の問い合わせを二重に投げて遅くなる
    from graph.kg import facets as facet_jobs
    waited = None
    if facet_jobs.busy(participant_id):
        report(4, 8, "あなたの意味づけから、本を探す準備をしています")
        waited = await run_in_threadpool(facet_jobs.wait_idle, participant_id,
                                         get_recommender().settings.background_wait_seconds)
        logger.info("推薦の前に裏の処理を待ちました %s: %s", participant_id, waited)

    def make_proposed() -> list[dict]:
        try:
            return get_recommender().recommend(participant_id, report, condition="proposed", shown=True,
                                               batch_id=batch_id, session_id=session_id, waited=waited)
        except RecommendError as e:   # 起点・候補がない（RecommendationRun に no_seeds などで残る）
            logger.info("推薦を作れませんでした %s: %s", participant_id, e)
            return []

    recs = await run_in_threadpool(_call, make_proposed)
    background_tasks.add_task(make_hidden_conditions, participant_id, batch_id, session_id, seed_isbns)
    async def _done(v):
        return v

    async def cover_of(isbn):
        try:
            return await fetch_cover(isbn)
        except Exception as e:  # noqa: BLE001 - 表紙がなくても置ける
            logger.info("表紙を取れませんでした %s: %s", isbn, e)
            return None

    # 表紙は推薦のときに確かめてある（取れない本は推薦しない）。確かめていないものだけ同時に取る
    covers = await asyncio.gather(*(cover_of(r["isbn"]) if r.get("cover") in (None, "unchecked")
                                    else _done(r["cover"]) for r in recs))
    out = []
    for r, cover in zip(recs, covers):
        reg = _register(db, r["book"], participant_id, cover)   # 書誌の登録だけ（本棚にはまだ置かない）
        db.commit()
        out.append({k: v for k, v in r.items() if k != "book"} | _detail(r["isbn"])
                   | {"cover": reg.cover, "layout_id": None})
    return {"recommendations": out, "reused": False}


@router.post("/{recommendation_id}/present")
def present(recommendation_id: str, db: Session = Depends(get_db),
            participant_id: str = Depends(resolve_participant_id)):
    """推薦を1冊、起点の本の右隣に配置して見せる（4.5）。見せた順番と時刻を残す。2回目は置き直さない。"""
    rec = _call(_repo().get_recommendation, recommendation_id)
    if rec is None or rec["user_id"] != participant_id:
        raise HTTPException(status_code=404, detail="この本棚の推薦ではありません")
    if rec.get("shown") is False:
        raise HTTPException(status_code=400, detail="見せない推薦です")
    row = db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
        ShelfLayout.recommendation_id == recommendation_id).first()
    if row is None:
        reg = db.query(RegisteredBook).filter(RegisteredBook.isbn == rec["isbn"]).first()
        if reg is None:
            raise HTTPException(status_code=404, detail="推薦の本の書誌がありません")
        row, _ = _place(db, participant_id, reg, {"id": recommendation_id, "anchor_isbn": rec["anchor_isbn"]})
        db.commit()
        _reflect(db, participant_id)
        order = rec.get("presented_count", 0) + 1
        _call(_repo().mark_presented, recommendation_id, order)
    return {"id": recommendation_id, "isbn": rec["isbn"], "layout_id": row.id, "anchor_isbn": rec["anchor_isbn"]}


@router.post("/{recommendation_id}/reason_shown")
def reason_shown(recommendation_id: str, participant_id: str = Depends(resolve_participant_id)):
    """カードの「理由を見る」を押した時刻を残す（4.5。本 → 理由の順に見せる）。"""
    rec = _call(_repo().get_recommendation, recommendation_id)
    if rec is None or rec["user_id"] != participant_id:
        raise HTTPException(status_code=404, detail="この本棚の推薦ではありません")
    _call(_repo().mark_reason_shown, recommendation_id)
    return {"id": recommendation_id}


# ------------------------------------------------------------ 研究者用: 推薦の記録（/research/recommendations）
# 研究者用（ヘッダ X-Research-Key。researcher.py）。ほかの参加者の発話・推薦の中身を返すので参加者には開かない
RESEARCHER = [Depends(require_researcher)]


@router.get("/runs/users", dependencies=RESEARCHER)
def run_users():
    """推薦の記録がある利用者の一覧。"""
    return {"users": _call(_repo().recommendation_run_users)}


@router.get("/runs", dependencies=RESEARCHER)
def runs(user_id: str | None = None, limit: int = 50, include_practice: bool = False,
         participant_id: str = Depends(resolve_participant_id)):
    """推薦の記録の一覧（新しい順）。user_id を省くと、今開いている本棚の利用者。
    実験を始めた利用者は、開始より後の記録だけ（include_practice=true で練習の記録も）。"""
    uid = user_id or participant_id
    start = _call(_repo().experiment_started_at, uid)
    since = None if include_practice else start
    return {"user_id": uid, "experiment_started_at": start,
            "runs": _call(_repo().list_recommendation_runs, uid, limit, since)}


@router.get("/runs/{run_id}", dependencies=RESEARCHER)
def run_detail(run_id: str):
    """推薦の記録1件: 段階A〜C の trace（起点・候補と得点・LLM の提案と検証）と、その回の推薦と反応。"""
    import json
    run = _call(_repo().get_recommendation_run, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="推薦の記録がありません")
    run["trace"] = json.loads(run["trace"] or "{}")
    return run


@router.get("/{recommendation_id}/run", dependencies=RESEARCHER)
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
