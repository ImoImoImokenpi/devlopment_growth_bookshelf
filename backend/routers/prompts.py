"""本棚からの問いかけ（試しの機能。中身は graph/prompts/shelf_prompts.py）。
やめるときは main.py の登録とこのファイルを外す。"""
from fastapi import APIRouter, Depends

from graph.prompts.shelf_prompts import shelf_prompts
from participant import resolve_participant_id

router = APIRouter(prefix="/prompts", tags=["prompts"])


@router.get("/shelf")
def get_shelf_prompts(participant_id: str = Depends(resolve_participant_id)):
    """今の本棚に合わせた短い問い（LLM は使わない）。"""
    try:
        return {"prompts": shelf_prompts(participant_id)}
    except Exception:
        # 試しの機能なので、作れなくても本棚の画面は止めない
        return {"prompts": []}
