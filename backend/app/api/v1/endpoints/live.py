"""Gemini Live Screen Assist token issuance endpoint.

Reuses CLUEZY's existing session/auth checks (`require_troubleshooter_identity`)
and anonymous daily token quota before issuing a short-lived ephemeral token.
"""

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gemini_live import (
    LiveTokenError,
    LiveTokenRequest,
    LiveTokenResponse,
    gemini_live_service,
)
from app.ai.vision import LiveGroqTurnResult, vision_analyzer
from app.api.deps import (
    TroubleshooterIdentity,
    get_db,
    require_troubleshooter_identity,
)
from app.schemas.common import APIResponse
from app.services.investigation_service import investigation_service

router = APIRouter()


class LiveGroqTurnRequest(BaseModel):
    spoken_text: Optional[str] = Field(default=None, max_length=2000)
    audio_base64: Optional[str] = Field(default=None)
    audio_mime_type: Optional[str] = Field(default="audio/webm", max_length=80)
    current_frame_base64: str = Field(..., min_length=32)
    previous_frame_base64: Optional[str] = Field(default=None)
    mime_type: Optional[str] = Field(default="image/jpeg", max_length=50)
    investigation_id: Optional[str] = Field(default=None, max_length=128)
    current_question: Optional[str] = Field(default=None, max_length=1000)
    voice_lang: Optional[str] = Field(default="en-IN", max_length=20)
    history: List[Dict[str, str]] = Field(default_factory=list)


async def _load_investigation_live_context(
    db: AsyncSession,
    identity: TroubleshooterIdentity,
    investigation_id: Optional[str],
) -> Optional[Dict[str, Any]]:
    if not investigation_id or investigation_id.startswith("OFFLINE-"):
        return None
    inv = await investigation_service.get_investigation(
        db=db,
        session_id=identity.session_id,
        user_id=identity.user_id,
        identifier=investigation_id,
    )
    latest_question: Optional[str] = None
    for m in reversed(inv.messages or []):
        if m.sender == "assistant":
            pres = (m.extra_data or {}).get("presentation") if isinstance(m.extra_data, dict) else None
            if isinstance(pres, dict) and isinstance(pres.get("question"), dict) and pres["question"].get("text"):
                latest_question = pres["question"]["text"]
            else:
                latest_question = (m.content or "").strip()
            break

    return {
        "reference_id": inv.reference_id,
        "title": inv.title,
        "category": inv.category,
        "problem_description": inv.problem_description,
        "evidence_summary": [
            f"{e.key}: {e.value}"
            for e in (inv.evidence or [])
            if e.key.lower() != "active_scenario_id" and e.value not in ("None", "unknown")
        ][:8],
        "causes_summary": [
            f"{c.title} ({c.likelihood}, {int(round((c.confidence_score or 0) * 100))}%)"
            for c in (inv.candidate_causes or [])
        ][:4],
        "latest_question": latest_question,
    }


@router.post(
    "/token",
    response_model=APIResponse[LiveTokenResponse],
    summary="Issue Ephemeral Gemini Live Token",
    description=(
        "Mint a short-lived, single-use Gemini Live ephemeral token seeded with the active "
        "CLUEZY investigation context so the browser can connect directly over WebSocket "
        "without exposing server credentials."
    ),
)
async def issue_live_token(
    payload: Optional[LiveTokenRequest] = None,
    identity: TroubleshooterIdentity = Depends(require_troubleshooter_identity),
    db: AsyncSession = Depends(get_db),
):
    req = payload or LiveTokenRequest()

    # Enforce anonymous session quota using CLUEZY's existing token-charging check
    if identity.session_id:
        await investigation_service._charge_session_tokens(db, identity.session_id, 500)

    investigation_context = await _load_investigation_live_context(db, identity, req.investigation_id)

    try:
        token_data = await gemini_live_service.create_ephemeral_token(
            investigation_context=investigation_context,
            current_question=req.current_question,
            voice_lang=req.voice_lang or "en-IN",
        )
    except LiveTokenError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "code": exc.code,
                "message": exc.message,
            },
        ) from exc

    if identity.session_id:
        await db.commit()

    return APIResponse(
        success=True,
        data=token_data,
        message="Short-lived Gemini Live session token issued.",
    )


@router.post(
    "/groq-turn",
    response_model=APIResponse[LiveGroqTurnResult],
    summary="Groq Vision Live Screen Assist Fallback Turn",
    description=(
        "Free Groq Vision fallback for Live Screen Assist when Gemini Live is unconfigured or unavailable. "
        "Analyzes the latest live screen frame (plus an optional earlier frame for change detection) alongside "
        "the user's spoken question and active CLUEZY investigation context."
    ),
)
async def groq_live_screen_turn(
    payload: LiveGroqTurnRequest,
    identity: TroubleshooterIdentity = Depends(require_troubleshooter_identity),
    db: AsyncSession = Depends(get_db),
):
    if identity.session_id:
        await investigation_service._charge_session_tokens(db, identity.session_id, 400)

    investigation_context = await _load_investigation_live_context(db, identity, payload.investigation_id)

    spoken_text = (payload.spoken_text or "").strip()
    transcribed_text: Optional[str] = None

    try:
        if not spoken_text and payload.audio_base64:
            transcribed_text = await vision_analyzer.transcribe_audio_base64(
                audio_base64=payload.audio_base64,
                audio_mime_type=payload.audio_mime_type or "audio/webm",
                voice_lang=payload.voice_lang or "en-IN",
            )
            spoken_text = transcribed_text.strip()
            if not spoken_text:
                if identity.session_id:
                    await db.rollback()
                return APIResponse(
                    success=True,
                    data=LiveGroqTurnResult(
                        spoken_reply="",
                        transcribed_text="",
                        provider="groq",
                        model_used="whisper-large-v3-turbo",
                        frames_analyzed=0,
                        image_bytes_received=0,
                    ),
                    message="No clear speech detected in audio clip.",
                )

        if not spoken_text:
            raise ValueError("Either spoken_text or audio_base64 must be provided.")

        result = await vision_analyzer.analyze_live_screen_turn(
            spoken_text=spoken_text,
            current_frame_base64=payload.current_frame_base64,
            previous_frame_base64=payload.previous_frame_base64,
            mime_type=payload.mime_type or "image/jpeg",
            investigation_context=investigation_context,
            current_question=payload.current_question,
            voice_lang=payload.voice_lang or "en-IN",
            history=payload.history,
        )
        result.transcribed_text = transcribed_text or spoken_text
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

    if identity.session_id:
        await db.commit()

    return APIResponse(
        success=True,
        data=result,
        message="Groq Live Screen Assist response generated.",
    )
