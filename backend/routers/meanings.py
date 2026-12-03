"""意味づけの反映 API（graph/kg/meaning_service.py、docs/meaning_method.md の8章）。

  POST /meanings/extract                                  対話から意味づけを取り出す（proposed）
  GET  /meanings?session_id=…                             その対話の意味づけ（確認の情報つき）
  GET  /meanings/deferred                                 「あとで」にした拡張の提案（次の対話の最初に出す）
  POST /meanings/no-meaning                               組について「特に理由はない」
  GET  /meanings/{id}/confirmation                        確認の文と本の一覧
  POST /meanings/{id}/confirm                             本ごとのチェック
  POST /meanings/{id}/books/{isbn}/rephrase-options       言い直しの候補
  POST /meanings/{id}/books/{isbn}/resolve                チェックを外した本: a〜d
  GET  /meanings/{id}/extension                           拡張の提案の候補（なければ null）
  POST /meanings/{id}/extension                           拡張の提案への答え

どの操作も elapsed_ms（画面に出してから答えるまでの時間）を受け取り、評価用のログに残す。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from graph.kg.errors import KgError, NotFoundError
from graph.kg.llm_json import LLMOutputError
from participant import resolve_participant_id
from utils.llm_modes import LLMDisabledError

router = APIRouter(prefix="/meanings")
logger = logging.getLogger(__name__)

_service = None


def _concept_writer(user_id: str, isbns: list[str], name: str) -> str | None:
    """確かめた肯定の意味づけを、今のグラフの Concept にも書く（今のアプリのおすすめ・対話の材料が読むため）。"""
    if not isbns or not name:
        return None
    from graph.main_kg.neo4j_crud import save_concept
    return save_concept(isbns, name[:30], participant_id=user_id, origin="dialogue", confidence="confirmed")


def get_service():
    global _service
    if _service is None:
        from graph.kg.embedding import get_embedder
        from graph.kg.meaning_service import MeaningService
        from graph.kg.sync import get_repository
        from utils.llm_provider import get_llm_client
        from graph.kg.facets import FacetGenerator, generate_in_background
        repo, llm = get_repository(), get_llm_client()
        facets = FacetGenerator(repo, llm)   # 観点（第4部 4.1）。前の版の件名・検索語（meaning_terms）は作らない

        def prefetch(user_id):
            # 推薦の段階A を先に走らせ、NDL の検索結果を貯めておく（第4部 改訂版 4.2）
            from routers.recommendations import get_recommender
            get_recommender().prefetch(user_id)

        def term_enricher(m):
            if facets.wanted(m):
                generate_in_background(facets, m.id, after=lambda: prefetch(m.user_id), user_id=m.user_id)

        _service = MeaningService(repo, llm, get_embedder(), concept_writer=_concept_writer,
                                  term_enricher=term_enricher)
    return _service


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except LLMDisabledError:
        raise HTTPException(status_code=503, detail="LLM は停止中です（LLM_MODE=off）")
    except LLMOutputError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except (KgError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


def _own_meaning(meaning_id: str, participant_id: str) -> None:
    m = _call(get_service().repo.get_meaning, meaning_id)
    if m.user_id != participant_id:
        raise HTTPException(status_code=404, detail="この本棚の意味づけではありません")


def _own_session(session_id: str, participant_id: str) -> None:
    if get_service().repo.session_user(session_id) != participant_id:
        raise HTTPException(status_code=404, detail="この本棚の対話ではありません")


class ExtractRequest(BaseModel):
    session_id: str
    cluster_id: str | None = None   # 2段階の対話のまとまり（そのまとまりの発話と本だけから取り出す）
    elapsed_ms: int | None = None


@router.post("/extract")
def extract(body: ExtractRequest, participant_id: str = Depends(resolve_participant_id)):
    _own_session(body.session_id, participant_id)
    return {"meanings": _call(get_service().extract, body.session_id, cluster_id=body.cluster_id,
                              elapsed_ms=body.elapsed_ms)}


@router.get("")
def list_meanings(session_id: str, participant_id: str = Depends(resolve_participant_id)):
    _own_session(session_id, participant_id)
    svc = get_service()
    return {"meanings": [svc.confirmation(m.id, m) for m in svc.repo.list_meanings(session_id=session_id)]}


@router.get("/deferred")
def deferred(participant_id: str = Depends(resolve_participant_id)):
    return {"extension": _call(get_service().deferred_extension, participant_id)}


class NoMeaningRequest(BaseModel):
    session_id: str
    isbns: list[str] = Field(min_length=2)
    elapsed_ms: int | None = None


@router.post("/no-meaning")
def no_meaning(body: NoMeaningRequest, participant_id: str = Depends(resolve_participant_id)):
    _own_session(body.session_id, participant_id)
    return _call(get_service().no_meaning, body.session_id, body.isbns, elapsed_ms=body.elapsed_ms)


@router.get("/{meaning_id}/confirmation")
def confirmation(meaning_id: str, participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().confirmation, meaning_id)


class ConfirmRequest(BaseModel):
    checks: dict[str, bool] = {}   # 本ごと: true = 当てはまる。false の本は resolve で a〜d を選ぶ
    applies: bool | None = None    # 本のない意味づけ（value）: 当てはまる／当てはまらない
    direction: str | None = None   # 好きな順（preference）: left（左の本ほど好き）/ right（右の本ほど好き）
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/confirm")
def confirm(meaning_id: str, body: ConfirmRequest, participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().confirm, meaning_id, checks=body.checks, applies=body.applies,
                 direction=body.direction, elapsed_ms=body.elapsed_ms)


class RelabelRequest(BaseModel):
    label: str
    confirm: bool = True           # False: 確認の画面の「言葉を直す」（本のチェックはそのまま。3.3）
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/relabel")
def relabel(meaning_id: str, body: RelabelRequest, participant_id: str = Depends(resolve_participant_id)):
    """言葉を本人の言葉に直す。confirm = True は思い入れのラベルを直して確かめる（第5部 5.4）、
    False は確認の画面で言い方だけを直す（3.3。直した文は Utterance（edit）に残す）。"""
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().relabel, meaning_id, body.label, confirm=body.confirm, elapsed_ms=body.elapsed_ms)


@router.post("/{meaning_id}/books/{isbn}/rephrase-options")
def rephrase_options(meaning_id: str, isbn: str, participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return {"options": _call(get_service().rephrase_options, meaning_id, isbn)}


class ResolveRequest(BaseModel):
    option: str                    # a 言葉が少し違う / b 理由が違う / c 特に理由はない / d 答えたくない
    text: str | None = None        # a: 選んだ文か入力した文、b: 問いへの答え
    source: str = "option"         # a: option（候補から選んだ）/ edit（自分で入力した）
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/books/{isbn}/resolve")
def resolve(meaning_id: str, isbn: str, body: ResolveRequest,
            participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().resolve, meaning_id, isbn, body.option, text=body.text, source=body.source,
                 elapsed_ms=body.elapsed_ms)


@router.get("/{meaning_id}/addable")
def addable(meaning_id: str, participant_id: str = Depends(resolve_participant_id)):
    """「本を足す」で選べる本（本棚の本のうち、この意味づけにまだ入っていない本）。"""
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().addable_books, meaning_id)


class AddBooksRequest(BaseModel):
    isbns: list[str]
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/books")
def add_books(meaning_id: str, body: AddBooksRequest, participant_id: str = Depends(resolve_participant_id)):
    """持ち主が選んだ本を、同じ分類として足す（3.3）。"""
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().add_books, meaning_id, body.isbns, elapsed_ms=body.elapsed_ms)


class RefineRequest(BaseModel):
    isbns: list[str]
    label: str
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/refine")
def refine(meaning_id: str, body: RefineRequest, participant_id: str = Depends(resolve_participant_id)):
    """まとまりの一部の本を、もっと細かい分類として分ける。もとのまとまりは残す（入れ子。3.3）。"""
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().refine, meaning_id, body.isbns, body.label, elapsed_ms=body.elapsed_ms)


class RestRequest(BaseModel):
    isbns: list[str]               # まだ細かく分けていない残りの本
    choice: str                    # vague（なんとなく並べている）/ keep（このままでよい）
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/rest")
def answer_rest(meaning_id: str, body: RestRequest, participant_id: str = Depends(resolve_participant_id)):
    """細分化のあとの「残りの本は、どうですか？」への答え（3.3）。"""
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().answer_rest, meaning_id, body.isbns, body.choice, elapsed_ms=body.elapsed_ms)


@router.get("/{meaning_id}/extension")
def extension(meaning_id: str, participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return {"extension": _call(get_service().extension, meaning_id)}


class ExtensionRequest(BaseModel):
    accepted: list[str] = []       # チェックした本（ほかの提示した本は declined）
    deferred: bool = False         # 「あとで答える」
    elapsed_ms: int | None = None


@router.post("/{meaning_id}/extension")
def decide_extension(meaning_id: str, body: ExtensionRequest,
                     participant_id: str = Depends(resolve_participant_id)):
    _own_meaning(meaning_id, participant_id)
    return _call(get_service().decide_extension, meaning_id, accepted=body.accepted, deferred=body.deferred,
                 elapsed_ms=body.elapsed_ms)
