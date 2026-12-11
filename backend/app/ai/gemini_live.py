"""Server-side Gemini Live API ephemeral token issuer for CLUEZY Live Screen Assist.

Keeps the long-lived GEMINI_API_KEY strictly on the server and mints single-use,
short-lived constrained tokens via Google's `v1alpha/auth_tokens` endpoint so the
browser can establish a direct WebSocket session for continuous screen frames,
microphone audio, and spoken replies.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from pydantic import BaseModel, Field

from app.core.config import settings

logger = logging.getLogger(__name__)

GEMINI_AUTH_TOKEN_URL = "https://generativelanguage.googleapis.com/v1alpha/auth_tokens"
GEMINI_LIVE_CONSTRAINED_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"
)


class LiveTokenError(Exception):
    """Raised when a Gemini Live ephemeral token cannot be minted."""

    def __init__(self, message: str, code: str = "LIVE_TOKEN_UNAVAILABLE", status_code: int = 503):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class LiveTokenRequest(BaseModel):
    investigation_id: Optional[str] = Field(
        default=None,
        max_length=128,
        description="Optional active investigation ID or reference ID (e.g. INV-1234) to seed context.",
    )
    current_question: Optional[str] = Field(
        default=None,
        max_length=1000,
        description="Current active troubleshooting step or question displayed in CLUEZY.",
    )
    voice_lang: Optional[str] = Field(
        default="en-IN",
        max_length=20,
        description="Preferred language locale (e.g. en-IN, hi-IN).",
    )


class LiveTokenResponse(BaseModel):
    token: str = Field(..., description="Short-lived single-use Gemini Live ephemeral token")
    ws_url: str = Field(..., description="Direct constrained Gemini Live WebSocket URL")
    model: str = Field(..., description="Locked Gemini Live model ID")
    expires_at: str = Field(..., description="ISO-8601 UTC timestamp when token expires")
    new_session_expires_at: str = Field(..., description="ISO-8601 UTC timestamp for opening the session")
    frame_rate_hz: float = Field(..., description="Recommended screen frame sampling rate in FPS")
    system_instruction: str = Field(..., description="Seeded CLUEZY troubleshooting system instruction")
    investigation_reference_id: Optional[str] = Field(default=None)


def build_live_system_instruction(
    investigation_context: Optional[Dict[str, Any]] = None,
    current_question: Optional[str] = None,
    voice_lang: str = "en-IN",
) -> str:
    """Build a focused, spoken-first system prompt seeded with the active CLUEZY investigation."""
    lang_note = (
        "Respond naturally in Hindi (or Hinglish for technical terms) matching the user."
        if (voice_lang or "").lower().startswith("hi")
        else "Respond concisely in clear, natural spoken English."
    )

    lines: List[str] = [
        "You are CLUEZY Live Screen Assist, a hands-free real-time technical troubleshooting assistant.",
        "You receive continuous live screen frames (~1 FPS) and live microphone audio from the user.",
        lang_note,
        "RULES FOR LIVE SCREEN ASSIST:",
        "1. Always ground your spoken answers in the LATEST visible screen frames. When the user switches apps, opens settings, runs a command, or asks 'What changed?' or 'Did that fix it?', compare what is currently visible against earlier frames and state specifically what changed or what error/status is currently on screen.",
        "2. Keep spoken replies concise (1 to 3 short sentences) and direct so the user can act while keeping their hands on the keyboard.",
        "3. Never read out long URLs, raw stack traces, or markdown symbols aloud.",
        "4. Guide one actionable step at a time and ask for confirmation or watch the screen to verify the result.",
    ]

    if investigation_context:
        lines.append("\nACTIVE CLUEZY INVESTIGATION CONTEXT:")
        if investigation_context.get("reference_id"):
            lines.append(f"- Reference: {investigation_context['reference_id']}")
        if investigation_context.get("title"):
            lines.append(f"- Issue Title: {investigation_context['title']}")
        if investigation_context.get("category"):
            lines.append(f"- Category: {investigation_context['category']}")
        if investigation_context.get("problem_description"):
            lines.append(f"- Problem Description: {investigation_context['problem_description']}")
        ev_list = investigation_context.get("evidence_summary") or []
        if ev_list:
            lines.append("- Known Evidence: " + "; ".join(ev_list[:8]))
        causes_list = investigation_context.get("causes_summary") or []
        if causes_list:
            lines.append("- Top Candidate Causes: " + "; ".join(causes_list[:4]))
        recent_q = investigation_context.get("latest_question")
        if recent_q and not current_question:
            current_question = recent_q

    if current_question:
        lines.append(f"- Current Troubleshooting Step / Question: {current_question}")

    return "\n".join(lines)


class GeminiLiveTokenService:
    """Issues short-lived Gemini Live ephemeral tokens without exposing server credentials."""

    def __init__(self) -> None:
        self._invalid_key_cache: Dict[str, datetime] = {}

    def _get_api_key(self) -> str:
        return (settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY") or "").strip()

    async def create_ephemeral_token(
        self,
        investigation_context: Optional[Dict[str, Any]] = None,
        current_question: Optional[str] = None,
        voice_lang: str = "en-IN",
    ) -> LiveTokenResponse:
        api_key = self._get_api_key()
        if not api_key:
            raise LiveTokenError(
                message=(
                    "Live Screen Assist requires a valid server-side GEMINI_API_KEY in backend/.env. "
                    "Ordinary Voice Mode and Share Screenshot remain available."
                ),
                code="GEMINI_KEY_NOT_CONFIGURED",
                status_code=503,
            )

        now = datetime.now(timezone.utc)
        cached_until = self._invalid_key_cache.get(api_key)
        if cached_until and cached_until > now:
            raise LiveTokenError(
                message=(
                    "The server's GEMINI_API_KEY was rejected by Google (invalid or expired key). "
                    "Falling back to free Groq Vision Live mode."
                ),
                code="GEMINI_KEY_INVALID",
                status_code=503,
            )
        expire_dt = now + timedelta(seconds=max(120, min(settings.GEMINI_LIVE_TOKEN_TTL_SECONDS, 3600)))
        new_session_dt = now + timedelta(seconds=max(30, min(settings.GEMINI_LIVE_NEW_SESSION_TTL_SECONDS, 300)))

        expire_iso = expire_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        new_session_iso = new_session_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        model = settings.GEMINI_LIVE_MODEL or "models/gemini-2.5-flash-native-audio-preview-12-2025"
        if not model.startswith("models/"):
            model = f"models/{model}"

        system_instruction = build_live_system_instruction(
            investigation_context=investigation_context,
            current_question=current_question,
            voice_lang=voice_lang,
        )

        payload = {
            "uses": 1,
            "expireTime": expire_iso,
            "newSessionExpireTime": new_session_iso,
            "bidiGenerateContentSetup": {
                "model": model,
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                },
                "systemInstruction": {
                    "parts": [{"text": system_instruction}],
                },
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
            },
        }

        try:
            async with httpx.AsyncClient(timeout=20.0) as http_client:
                resp = await http_client.post(
                    GEMINI_AUTH_TOKEN_URL,
                    headers={
                        "x-goog-api-key": api_key,
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
        except httpx.TimeoutException as exc:
            logger.warning("Timed out while requesting Gemini Live ephemeral token.")
            raise LiveTokenError(
                message="Timed out contacting Gemini Live token service. Please try again.",
                code="LIVE_TOKEN_TIMEOUT",
                status_code=504,
            ) from exc
        except httpx.RequestError as exc:
            logger.error(f"Network error contacting Gemini Live token service: {type(exc).__name__}")
            raise LiveTokenError(
                message="Could not reach Gemini Live token service. Check network connectivity.",
                code="LIVE_TOKEN_NETWORK_ERROR",
                status_code=503,
            ) from exc

        if resp.status_code != 200:
            err_reason = ""
            try:
                err_json = resp.json()
                err_reason = err_json.get("error", {}).get("message", "")
            except Exception:
                err_reason = resp.text[:200]
            logger.warning(f"Gemini Live auth_tokens returned HTTP {resp.status_code}: {err_reason}")

            if resp.status_code in (400, 401, 403) and ("API key" in err_reason or "API_KEY_INVALID" in resp.text):
                self._invalid_key_cache[api_key] = datetime.now(timezone.utc) + timedelta(minutes=5)
                raise LiveTokenError(
                    message=(
                        "The server's GEMINI_API_KEY was rejected by Google (invalid or expired key). "
                        "Update GEMINI_API_KEY in backend/.env to enable Live Screen Assist."
                    ),
                    code="GEMINI_KEY_INVALID",
                    status_code=503,
                )

            raise LiveTokenError(
                message=f"Gemini Live token service rejected the request (HTTP {resp.status_code}).",
                code="LIVE_TOKEN_PROVIDER_ERROR",
                status_code=503,
            )

        data = resp.json()
        ephemeral_token = data.get("name") or data.get("token")
        if not ephemeral_token:
            raise LiveTokenError(
                message="Gemini Live token service returned an empty token.",
                code="LIVE_TOKEN_EMPTY",
                status_code=502,
            )

        return LiveTokenResponse(
            token=ephemeral_token,
            ws_url=GEMINI_LIVE_CONSTRAINED_WS_URL,
            model=model,
            expires_at=expire_iso,
            new_session_expires_at=new_session_iso,
            frame_rate_hz=settings.GEMINI_LIVE_FRAME_RATE_HZ,
            system_instruction=system_instruction,
            investigation_reference_id=(investigation_context or {}).get("reference_id"),
        )


gemini_live_service = GeminiLiveTokenService()
