"""The owner's model tiers (Settings)."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from app.services.auth import require_auth
from app.services.harness import all_harnesses, harness_order
from app.services.tasks.model_tiers import EFFORTS, TIERS, change_tier, permitted_models, read_tiers

router = APIRouter(prefix="/api/model-tiers", tags=["model-tiers"], dependencies=[Depends(require_auth)])


class TierChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tier: Literal["small", "normal", "large"]
    model: str | None = None
    effort: Literal["low", "medium", "high"] | None = None
    reset: bool = False


def _view(tiers: dict) -> dict:
    return {"tiers": [{"tier": tier, **tiers[tier]} for tier in TIERS], "efforts": list(EFFORTS),
            "harnesses": [item.id for item in harness_order()],
            "models": {identifier: [model for model in permitted_models() if harness.owns_model(model)]
                       for identifier, harness in all_harnesses().items()}}


@router.get("")
async def get_tiers():
    return _view(await read_tiers())


@router.put("")
async def put_tier(request: TierChange):
    try:
        return _view(await change_tier(request.tier, model=request.model, effort=request.effort, reset=request.reset))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
