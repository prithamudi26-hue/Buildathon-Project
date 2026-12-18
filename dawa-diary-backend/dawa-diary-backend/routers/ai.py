from fastapi import APIRouter, Depends

from auth import current_user, rate_limit
from schemas import ExplainIn
from services.ai_explain import explain

router = APIRouter(tags=["ai"])


@router.post("/ai/explain")
def ai_explain(body: ExplainIn, user=Depends(current_user), _=Depends(rate_limit("explain", 30, 60))):
    return explain(body.model_dump())
