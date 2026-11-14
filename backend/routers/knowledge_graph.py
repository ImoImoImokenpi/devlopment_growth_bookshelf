"""知識グラフ API（育つ本棚の画面から使うものだけ）。

- 本の詳細パネル: 感想の読み込み（/book/{isbn}/basic）と保存（/book/{isbn}/impression）
- 見出しの冊数など: /growth

意味づけ(Concept)の追加は本棚対話（routers/dialogue.py）から行う。
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from graph.main_kg.neo4j_crud import get_book_basic, get_growth_stats, save_book_impression
from graph.recommendation.store import get_book_recommendation
from graph.main_kg.related import DEFAULT_YEARS, related_books
from graph.main_kg.summaries import get_book_summary
from graph.main_kg.reading import READ_STATUSES
from participant import resolve_participant_id

router = APIRouter(prefix="/knowledge_graph")


def _rows(isbn: str, participant_id: str):
    from database import SessionLocal
    import read_status as rs
    db = SessionLocal()
    return db, rs.present_rows(db, participant_id, isbn)


@router.get("/book/{isbn}/basic")
def get_book_basic_endpoint(isbn: str, participant_id: str = Depends(resolve_participant_id)):
    """本の詳細パネル用：書誌情報と感想を返す。
    おすすめで加わった本なら、おすすめの理由（recommendation）も付ける。"""
    data = get_book_basic(isbn, participant_id=participant_id)
    if not data:
        raise HTTPException(status_code=404, detail="本が見つかりません")
    data["recommendation"] = get_book_recommendation(participant_id, isbn)
    # 本の概要（LLMが書誌の内容紹介文からまとめたもの。持ち主の意味づけとは別）
    data["summary"] = get_book_summary(isbn)
    # 読了状態は本棚（SQLite。read_status.py）が正。同じ本が何冊あっても、1冊でも読んでいれば read
    import read_status as rs
    db, rows = _rows(isbn, participant_id)
    try:
        agg = rs.aggregate(rows)
        data["read_status"] = agg["read_status"] if agg else None
        data["acquired_via"] = agg["acquired_via"] if agg else None
    finally:
        db.close()
    return data


@router.get("/book/{isbn}/bibliographic")
def get_book_bibliographic(isbn: str):
    """本の詳細パネル用の書誌（確定スキーマの知識グラフ。graph/kg）。
    書名・著者（役割つき・書誌の順）・出版社・発行日・版・ページ数・分類・件名・シリーズ。
    まだ同期されていない本は 404（画面は登録データ /register/{isbn} の値を出す）。"""
    from graph.kg.sync import get_book_detail
    try:
        detail = get_book_detail(isbn)
    except Exception as e:  # noqa: BLE001 - 知識グラフが使えなくても画面は登録データで出せる
        raise HTTPException(status_code=503, detail=f"知識グラフを読めませんでした: {e}")
    if detail is None:
        raise HTTPException(status_code=404, detail="知識グラフにまだこの本がありません")
    data = detail.model_dump(mode="json")
    data["ndl_url"] = (f"https://ndlsearch.ndl.go.jp/books/R100000002-I{detail.ndl_bib_id}"
                       if detail.ndl_bib_id else None)
    for c in data["creators"]:
        c["has_authority"] = not c["ndl_auth_id"].startswith("name:")
    return data


class ImpressionRequest(BaseModel):
    text: str


@router.post("/book/{isbn}/impression")
def save_book_impression_endpoint(
    isbn: str,
    body: ImpressionRequest,
    participant_id: str = Depends(resolve_participant_id),
):
    """1冊ごとの個人的な感想を保存する。
    上書きではなく追記なので、感想の変遷が履歴として残る。"""
    save_book_impression(isbn, body.text, participant_id=participant_id)
    return {"ok": True}


class ReadStatusRequest(BaseModel):
    status: str  # "read" / "unread"


@router.post("/book/{isbn}/read-status")
def save_read_status(
    isbn: str,
    body: ReadStatusRequest,
    participant_id: str = Depends(resolve_participant_id),
):
    """読んだ・まだ読んでいないを記録する（本棚にあるその本のすべての1冊）。まだ読んでいない本は推薦の起点にしない。
    行ごとに変えるときは PATCH /bookshelf/books/{layout_id}/read_status。"""
    import read_status as rs
    if body.status not in READ_STATUSES:
        raise HTTPException(status_code=400, detail="status は read か unread です")
    db, rows = _rows(isbn, participant_id)
    try:
        if not rows:
            raise HTTPException(status_code=404, detail="この本棚にその本はありません")
        rs.set_status(db, participant_id, rows, body.status)
    finally:
        db.close()
    return {"ok": True, "status": body.status}


@router.get("/book/{isbn}/related")
def get_related_books(
    isbn: str,
    years: int = Query(DEFAULT_YEARS, ge=0, le=100),
    participant_id: str = Depends(resolve_participant_id),
):
    """本棚の中で、この本と関係する本（同じ著者・同じ分類・年代が近い・隣り合う）。
    保存せずにそのつど知識グラフから求める。years は「年代が近い」とみなす差（既定5年、ちょうどを含む）。"""
    data = related_books(participant_id, isbn, years)
    if data is None:
        raise HTTPException(status_code=404, detail="この本棚にその本はありません")
    return data


@router.get("/growth")
def get_growth_endpoint(participant_id: str = Depends(resolve_participant_id)):
    """見出しの冊数などの元になる量（本の数・意味づけの数・感想の数）。"""
    return get_growth_stats(participant_id)
