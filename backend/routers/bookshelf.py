from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel
from typing import List, Optional
from models import ShelfLayout, ShelfDesign, RegisteredBook
from sqlalchemy.orm import Session
from database import get_db
from participant import resolve_participant_id
from shelf_period import DEFAULT_PERIOD, PRESENT, normalize_period
from graph.main_kg.neo4j_driver import get_session
from graph.main_kg.neo4j_crud import (
    update_shelf_layout_chain, remove_book_ownership, reconcile_shelf,
)
from graph.dialogue.store import get_session_info as get_dialogue_session_info
from graph.recommendation.store import normalize_recommended_for
from graph.main_kg.reading import unread_cond
from graph.recommendation.store import mark_removed_by_isbn as mark_recommendation_removed
from graph.placement_analysis.profile import compute_and_save_placement_profile
import logging
from utils.shelf_geometry import SHELF_MODE
from utils.shelf_utils import ShelfService
from graph.kg.sync import sync_in_background as kg_sync_in_background

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/bookshelf", tags=["bookshelf"])

SHELF_MAX_WIDTH_PX = 800  # ShelfDesign.shelf_max_width に置き換えてもよい


def _period_param(period: str = Query(DEFAULT_PERIOD)) -> str:
    """「過去/現在」2本棚の動作確認用。period="present"（既定）は従来通りの
    本棚で、Neo4j側の研究データ（OWNS・概念グラフ・配置分析・投影スタイル分析）
    とも連携する。period="past" はSQL上の並びだけを別に持つ振り返り用の棚で、
    Neo4j側には一切書き込まない（研究データを汚さないため）。"""
    return normalize_period(period)


def _get_or_create_design(db: Session, participant_id: str, period: str) -> ShelfDesign:
    design = (
        db.query(ShelfDesign)
        .filter(ShelfDesign.participant_id == participant_id, ShelfDesign.period == period)
        .first()
    )
    if not design:
        design = ShelfDesign(participant_id=participant_id, period=period, total_shelves=1)
        db.add(design)
        db.flush()
    return design


class GridColsRequest(BaseModel):
    cols: int
    # 減らすとなくなる列に本があるとき、下の行へ折り返してよいか（持ち主が確認したか）
    allow_wrap: bool = False


@router.post("/grid-cols")
def set_grid_cols(
    body: GridColsRequest,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    """グリッドの本棚の1行のマス数を変える。減らしたときにはみ出した本は下の行へ折り返す。
    並びが変わるので、今の本棚なら知識グラフの隣り合わせも写し直す（移動の記録はしない）。"""
    service = ShelfService()
    current = service.grid_cols(db, participant_id, period)
    if body.cols < current and not body.allow_wrap:
        # なくなる列（body.cols 列目より右）に本があれば、確認なしには折り返さない
        service.normalize_grid(db, participant_id, period)
        blocked = (
            db.query(ShelfLayout)
            .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == period,
                    ShelfLayout.order_index >= body.cols)
            .count()
        )
        if blocked:
            db.rollback()
            raise HTTPException(
                status_code=409,
                detail={"message": "なくなる列に本があります", "books_in_removed_columns": blocked},
            )
    cols = service.set_grid_cols(db, participant_id, period, body.cols)
    db.commit()
    if period == PRESENT:
        _sync_chain_from_db(db, participant_id)
    return {"grid_cols": cols}


@router.post("/add_shelves")
def add_shelves(
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    design = _get_or_create_design(db, participant_id, period)
    design.total_shelves = (design.total_shelves or 0) + 1
    db.commit()
    return {"total_shelves": design.total_shelves}


@router.post("/remove_shelves")
def remove_shelves(
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    design = (
        db.query(ShelfDesign)
        .filter(ShelfDesign.participant_id == participant_id, ShelfDesign.period == period)
        .first()
    )
    if not design or design.total_shelves <= 1:
        raise HTTPException(status_code=400, detail="これ以上段を削除できません")

    last_shelf_index = design.total_shelves -1

    # 一番下の段に本があるか確認
    books_on_last = db.query(ShelfLayout)\
        .filter(ShelfLayout.participant_id == participant_id,
                ShelfLayout.period == period,
                ShelfLayout.shelf_index == last_shelf_index)\
        .count()

    if books_on_last > 0:
        raise HTTPException(status_code=400, detail="一番下の段に本があるため削除できません")

    design.total_shelves -= 1
    db.commit()

    return {"total_shelves": design.total_shelves}

FRAME     = 20   # 棚の左右フレーム幅（フロントと合わせる）
SPINE_GAP = 2

class BookPosition(BaseModel):
    id:          int  # ShelfLayoutの行id。棚に同じ本を複数冊置けるため、isbnだけでは1冊を特定できない
    isbn:        str
    shelf_index: int
    x_pos:       float | None = 0
    order_index: int = 0  # 互換性のため残す

class SyncLayoutRequest(BaseModel):
    layout: List[BookPosition]
    # ユーザーが実際にドラッグした本。挿し込みで押し出されただけの本と区別し、
    # 移動の記録・次の対話のきっかけ(pendingMoves)はこの本だけを対象にする。
    moved_isbns: List[str] = []
    # 対話パネルを開いている間の並べ替えなら、その対話のID。
    # 対話中の移動だけを移動履歴(PlacementEvent)として残す。
    dialogue_session_id: Optional[str] = None



@router.get("/")
def fetch_bookshelf(
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    design = _get_or_create_design(db, participant_id, period)
    db.commit()

    # グリッドの本棚では、背表紙の本棚の並びが残っていればマスに合わせ直す（初回だけ）
    if SHELF_MODE == "grid" and ShelfService().normalize_grid(db, participant_id, period):
        db.commit()
        if period == PRESENT:
            _sync_chain_from_db(db, participant_id)

    layouts = db.query(ShelfLayout)\
        .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == period)\
        .order_by(ShelfLayout.shelf_index, ShelfLayout.x_pos)\
        .all()

    if not layouts:
        return {"shelves": [], "total_shelves": design.total_shelves,
                "grid_cols": ShelfService().grid_cols(db, participant_id, period)}

    layout_map = {l.isbn: l for l in layouts}

    title_map: dict[str, str] = {}
    possessed_since_map: dict[str, str | None] = {}
    # 意味づけからのおすすめで加わった本（routers/recommend.py）。本棚では別の見た目で描く
    recommended_map: dict[str, str] = {}
    # 前回の対話より後に加わった本（画面で「新」の印を付ける）。次の対話が始まると消える。
    # 対話をまだしていないうちは、それまでの追加は整理なので印を付けない（対話のきっかけと同じ決まり）。
    new_isbns: set[str] = set()
    # まだ読んでいない本（graph/main_kg/reading.py。おすすめの根拠にしない）
    unread_isbns: set[str] = set()
    # possessedSince（OWNS）は「今、実際に持っている本棚」を前提にした研究データ
    # なので、period="present" のときだけNeo4jから引く。「過去」の棚は仮の並びで
    # 実際の所有関係を表さないため、常に未設定（褪せ演出なし）として扱う。
    if period == PRESENT:
        with get_session() as session:
            result = session.run(
                f"""
                MATCH (b:Book) WHERE b.isbn IN $isbns
                OPTIONAL MATCH (:Participant {{participantId: $pid}})-[own:OWNS]->(b)
                OPTIONAL MATCH (s:DialogueSession {{participantId: $pid}})
                WITH b, own, max(s.startedAt) AS since
                RETURN b.isbn AS isbn, b.title AS title, toString(own.possessedSince) AS possessed_since,
                       own.addedBy AS added_by, own.recommendedFor AS recommended_for,
                       since IS NOT NULL AND own.addedAt > since AS is_new,
                       own IS NOT NULL AND {unread_cond('own')} AS unread
                """,
                isbns=list(layout_map.keys()),
                pid=participant_id,
            )
            for r in result:
                title_map[r["isbn"]] = r["title"]
                possessed_since_map[r["isbn"]] = r["possessed_since"]
                if r["added_by"] == "recommendation":
                    recommended_map[r["isbn"]] = normalize_recommended_for(r["recommended_for"])
                if r["is_new"]:
                    new_isbns.add(r["isbn"])
                if r["unread"]:
                    unread_isbns.add(r["isbn"])

    reg_books = db.query(RegisteredBook).filter(RegisteredBook.isbn.in_(list(layout_map.keys()))).all()
    # period="past" ではNeo4jを引かないので、タイトルはRegisteredBook（登録時に
    # NDL/Google Booksから取得済み）から補う。
    reg_title_map = {rb.isbn: rb.title for rb in reg_books}
    spine_map = {rb.isbn: rb.spine_image for rb in reg_books}
    ndc_map = {rb.isbn: rb.ndc for rb in reg_books}
    # ShelfLayout.cover は配置時に埋められておらず常に空のため、登録時に
    # NDL/Google Booksから取得済みの RegisteredBook.cover（表表紙）を使う
    cover_map = {rb.isbn: rb.cover for rb in reg_books}
    # 統制UI（グリッド型）のソート（著者・登録日等）に使うため、本棚UIでは
    # 使っていない書誌項目もここでまとめて持たせる（データ層は共通化する）
    authors_map = {rb.isbn: (rb.authors.split(",") if rb.authors else []) for rb in reg_books}
    publisher_map = {rb.isbn: rb.publisher for rb in reg_books}
    published_year_map = {rb.isbn: rb.published_year for rb in reg_books}
    registered_at_map = {rb.isbn: rb.registered_at.isoformat() if rb.registered_at else None for rb in reg_books}

    shelves: dict[int, list] = {}
    for l in layouts:
        shelves.setdefault(l.shelf_index, []).append({
            "id":              l.id,
            "isbn":            l.isbn,
            "title":           title_map.get(l.isbn) or reg_title_map.get(l.isbn, ""),
            "cover":           cover_map.get(l.isbn),
            "spine_image":     spine_map.get(l.isbn),
            "size_label":      l.size_label,
            "shelf_index":     l.shelf_index,
            "x_pos":           l.x_pos,
            "order_index":     l.order_index,
            "pages":           l.pages,
            "height_mm":       l.height_mm,
            "ndc":             ndc_map.get(l.isbn),
            "authors":         authors_map.get(l.isbn, []),
            "publisher":       publisher_map.get(l.isbn),
            "published_year":  published_year_map.get(l.isbn),
            "registered_at":   registered_at_map.get(l.isbn),
            "possessed_since": possessed_since_map.get(l.isbn),
            "recommended":     l.isbn in recommended_map,
            "recommended_for": recommended_map.get(l.isbn),
            "is_new":          l.isbn in new_isbns,
            # 読了状態は本棚（SQLite）が正（read_status.py）
            "unread":          (l.read_status or "read") == "unread" and not l.provisional,
            "read_status":     l.read_status or "read",
            "acquired_via":    l.acquired_via or "manual",
            # 推薦の仮置き（半透明で描き、選ぶと理由を出す）
            "provisional":       bool(l.provisional),
            "recommendation_id": l.recommendation_id,
        })

    return {
        "shelves":       [{"shelf_index": k, "books": v} for k, v in sorted(shelves.items())],
        "total_shelves": design.total_shelves,
        "grid_cols":     ShelfService().grid_cols(db, participant_id, period),
    }


def _run_placement_analysis_sync(participant_id: str) -> None:
    """配置完了イベントを受けて本棚の物理配置分析（高さ・色・著者・ジャンル×配置・
    孤立本・デザイン根拠）を再計算する（バックグラウンド実行）。
    update_shelf_layout_chain がすでにSHELF_NEXT/ShelfPositionをNeo4jへ反映済みの
    前提で動くため、この関数の直前で呼ぶこと。失敗しても本棚の保存自体は無関係。

    グリッドの本棚では計算しない。指標の多く（高さ・色・本の間隔）は背表紙の本棚の
    見た目を前提にしていて、グリッドでは意味をなさないうえ、結果はアプリのどこでも使っていない
    （読むのは研究用の scripts/kg_to_text.py だけ）。背表紙の本棚に戻せば、また計算する。"""
    if SHELF_MODE == "grid":
        return
    try:
        compute_and_save_placement_profile(participant_id)
    except Exception as e:
        logger.warning("本棚配置分析システムへの反映に失敗しました: %s", e)


def _sync_chain_from_db(db: Session, participant_id: str) -> None:
    """SQLite の今の並びを知識グラフ（ShelfPosition・SHELF_NEXT）へ写す。移動の記録はしない。"""
    payload = [
        {"id": r.id, "isbn": r.isbn, "shelf_index": r.shelf_index, "x_pos": r.x_pos,
         "order_index": r.order_index, "pages": r.pages or 200, "height_mm": r.height_mm}
        for r in db.query(ShelfLayout)
        .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
                ShelfLayout.provisional.isnot(True))   # 推薦の仮置きは今の知識グラフに写さない
    ]
    try:
        update_shelf_layout_chain(payload, participant_id=participant_id, moved_isbns=[])
    except Exception as e:
        logger.warning("グリッドに合わせた並びを知識グラフへ写せませんでした: %s", e)


@router.post("/sync-layout")
async def sync_layout(
    body: SyncLayoutRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    try:
        # 推薦の仮置きの本が動かされたら「別の場所に置いた」として棚に加える（routers/recommendations.py）。
        # 動いたかを確かめるため、位置を書き換える前に呼ぶ
        moved_recs = []
        if period == PRESENT:
            from routers.recommendations import settle_moved_provisional
            moved_recs = settle_moved_provisional(db, participant_id, body.layout, background_tasks,
                                                  body.moved_isbns)
        for pos in body.layout:
            # idで1冊ごとに更新する（isbnだけだと、同じ本が2冊あるとき
            # どちらの行を更新すべきか特定できない）。
            db.query(ShelfLayout)\
                .filter(ShelfLayout.id == pos.id,
                        ShelfLayout.participant_id == participant_id,
                        ShelfLayout.period == period)\
                .update({
                    "shelf_index": pos.shelf_index,
                    "x_pos":       round(pos.x_pos, 2),
                    "order_index": pos.order_index,
                }, synchronize_session=False)

        db.commit()

        # period="past" は振り返り用の仮の並びで、実際の所有関係ではない。
        # Neo4j側の SHELF_NEXT・投影スタイル分析・配置分析は「今の実際の蔵書」を
        # 前提にした研究データなので、period="present" のときだけ連携する。
        if period == PRESENT:
            ids = [pos.id for pos in body.layout]
            pages_map = {
                r.id: r.pages
                for r in db.query(ShelfLayout)
                           .filter(ShelfLayout.participant_id == participant_id,
                                   ShelfLayout.period == period,
                                   ShelfLayout.id.in_(ids),
                                   ShelfLayout.provisional.isnot(True))   # 推薦の仮置きは今の知識グラフに写さない
                           .all()
            }
            neo4j_payload = [
                {**pos.model_dump(), "pages": pages_map[pos.id]}
                for pos in body.layout if pos.id in pages_map
            ]
            # 終わった対話・他人の対話のIDが来たら、対話の外の並べ替えとして扱う
            dialogue_session_id = None
            if body.dialogue_session_id:
                info = get_dialogue_session_info(participant_id, body.dialogue_session_id)
                if info and info["status"] == "active":
                    dialogue_session_id = body.dialogue_session_id
            payload_isbns = {p["isbn"] for p in neo4j_payload}
            update_shelf_layout_chain(
                neo4j_payload, participant_id=participant_id,
                moved_isbns=[i for i in body.moved_isbns if i in payload_isbns],   # 仮置きの本は除く
                dialogue_session_id=dialogue_session_id,
            )
            # 画面の本棚にない本が知識グラフに残っていたら外す（SQLite側だけが変わった場合の残り）
            shelf_isbns = [
                r.isbn for r in db.query(ShelfLayout.isbn)
                .filter(ShelfLayout.participant_id == participant_id, ShelfLayout.period == PRESENT,
                        ShelfLayout.provisional.isnot(True))
            ]
            reconcile_shelf(participant_id, shelf_isbns)

            # 投影スタイル分析(ShelvedBook/Work/Group/StyleProfile)の自動反映は止めた。
            # 「みんなの本棚」の比較で必要になったときだけ、その場で作られる
            # (routers/knowledge_graph.py の _ensure_style_profile_exists)。
            background_tasks.add_task(_run_placement_analysis_sync, participant_id)
            # 確定スキーマの知識グラフ（書誌・配置）へ写す（graph/kg/sync.py）
            background_tasks.add_task(kg_sync_in_background, participant_id)

        return {"status": "success", "moved_recommendations": moved_recs}
    except Exception as e:
        import traceback
        traceback.print_exc()
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

class ReadStatusBody(BaseModel):
    read_status: str   # "read" / "unread"


@router.patch("/books/{layout_id}/read_status")
def change_read_status(
    layout_id: int,
    body: ReadStatusBody,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
):
    """本棚の1冊の読了状態を変える（read_status.py）。ログを残し、知識グラフに写す。
    読んでない → 読んだ に変わったら、次の対話で「読んでみてどうだったか」をたずねる。"""
    import read_status as rs
    row = (db.query(ShelfLayout)
           .filter(ShelfLayout.id == layout_id, ShelfLayout.participant_id == participant_id,
                   ShelfLayout.period == PRESENT).first())
    if row is None or row.provisional:
        raise HTTPException(status_code=404, detail="本棚にその本はありません")
    try:
        rs.set_status(db, participant_id, [row], body.read_status)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "layout_id": layout_id, "read_status": row.read_status}


@router.delete("/remove-book/{layout_id}")
def remove_book_from_shelf(
    layout_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    participant_id: str = Depends(resolve_participant_id),
    period: str = Depends(_period_param),
):
    """layout_id は ShelfLayout の行id。棚には同じISBNの本を複数冊置けるため、
    isbnだけでは「どの1冊を外すか」を特定できない。"""
    layout = (
        db.query(ShelfLayout)
        .filter(ShelfLayout.id == layout_id,
                ShelfLayout.participant_id == participant_id,
                ShelfLayout.period == period)
        .first()
    )
    if not layout:
        raise HTTPException(status_code=404, detail="本が見つかりません")
    isbn = layout.isbn
    provisional = bool(layout.provisional)
    if provisional:
        # 推薦の仮置きの本: 「いらない」と同じに扱う（持ち主の本ではないので、知識グラフは触らない）
        from routers.recommendations import reject_removed_provisional
        reject_removed_provisional(participant_id, layout)
    db.delete(layout)
    db.commit()
    if period != PRESENT or provisional:
        return {"status": "deleted", "isbn": isbn}
    # 確定スキーマの知識グラフ（書誌・配置）へ写す（所持の終わり・並び）
    background_tasks.add_task(kg_sync_in_background, participant_id)
    # Book ノードは他の被験者も持ちうるので消さず、所有関係だけ外す。
    # ただし同じ本をまだ他に何冊か（present）棚に持っている場合は、
    # 所有関係自体は変わらないので外さない。
    remaining = db.query(ShelfLayout).filter(
        ShelfLayout.participant_id == participant_id,
        ShelfLayout.period == PRESENT,
        ShelfLayout.isbn == isbn,
    ).count()
    try:
        if remaining == 0:
            remove_book_ownership(isbn, participant_id=participant_id)
            # おすすめで加わった本なら、受け入れられなかった記録として残す（次のおすすめと対話に生かす）
            mark_recommendation_removed(participant_id, isbn)
        # 外したあとの並び（隣どうし）を知識グラフに写す
        _sync_chain_from_db(db, participant_id)
    except Exception as e:
        # SQLite からは外れているので、知識グラフに残った分は次の本棚の読み込み（reconcile）で直る
        logger.warning("本を外したことを知識グラフに反映できませんでした isbn=%s: %s", isbn, e)
    return {"status": "deleted", "isbn": isbn}
