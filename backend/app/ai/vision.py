"""Vision-capable screenshot analyzer for CLUEZY troubleshooting.

Processes user-approved screenshot bytes on the server (keeping all AI provider
credentials server-side), extracts visible technical evidence, and returns a
validated TurnPresentation so CLUEZY can render structured guidance and speak
the next step aloud.
"""

import base64
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.ai.client import groq_client
from app.core.config import settings
from app.schemas.message import (
    TurnCheckItem,
    TurnPresentation,
    TurnQuestion,
    build_fallback_turn_presentation,
    sanitize_spoken_sentence,
)

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_MIME_TYPES = {"image/png", "image/jpeg", "image/jpg", "image/webp"}
MAX_DECODED_IMAGE_BYTES = 4_500_000  # 4.5 MB raw binary cap
MIN_DECODED_IMAGE_BYTES = 64

VISION_SYSTEM_PROMPT = """You are CLUEZY, an evidence-driven technical troubleshooting assistant analyzing a user-approved screenshot.

Inspect the actual screenshot carefully (error codes, dialogs, command outputs, network icons, browser errors, settings toggles, logs) and connect what you visually observe to the active troubleshooting investigation and current question.

STRICT OUTPUT REQUIREMENTS:
Return ONLY valid JSON matching this exact schema (no markdown fences):
{
  "observed_summary": "1-2 factual sentences stating exactly what is visible in the screenshot.",
  "extracted_evidence": [
    {
      "category": "error | network | os | software | hardware | config",
      "key": "Short fact label (e.g. Browser Error Code)",
      "value": "Observed value from the screenshot",
      "confidence": 0.9
    }
  ],
  "diagnostic_guidance": "Concise troubleshooting explanation linking the screenshot findings to the active issue.",
  "summary": "One-line plain summary of what the screenshot shows and the next focus (no '...' truncation).",
  "spoken": "Plain conversational spoken reply (<= 35 words, no markdown, no URLs, no lists) telling the user what you saw and the immediate next step or question.",
  "checks": [
    {
      "title": "Short check title",
      "detail": "Clear instruction for the user",
      "command": "Optional safe command or null"
    }
  ],
  "question": {
    "text": "Single clear next diagnostic question for the user?",
    "options": ["Option 1", "Option 2", "I'm not sure"]
  },
  "wifi_evidence_hints": {
    "ip_reachable": null,
    "has_valid_ip": null,
    "gateway_ping_success": null,
    "other_devices_working": null,
    "router_wan_down": null
  }
}

RULES:
- Ground every claim in what is genuinely visible in the image; if text is blurry or unreadable, say so honestly.
- Keep `checks` to at most 3 items.
- Keep `spoken` under 35 words, plain sentences only, no markdown or URLs.
- Only populate a boolean in `wifi_evidence_hints` if the screenshot unambiguously proves it (e.g. `ping 1.1.1.1` reply -> `ip_reachable: true`, `169.254.x.x` in `ipconfig` -> `has_valid_ip: false`). Otherwise leave null.
"""


class VisionEvidenceItem(BaseModel):
    category: str = Field(default="visual")
    key: str = Field(..., min_length=1, max_length=100)
    value: str = Field(..., min_length=1, max_length=500)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class VisionModelPayload(BaseModel):
    observed_summary: str = Field(..., min_length=1)
    extracted_evidence: List[VisionEvidenceItem] = Field(default_factory=list)
    diagnostic_guidance: str = Field(default="")
    summary: str = Field(default="")
    spoken: str = Field(default="")
    checks: List[Dict[str, Any]] = Field(default_factory=list)
    question: Dict[str, Any] = Field(default_factory=dict)
    wifi_evidence_hints: Dict[str, Optional[bool]] = Field(default_factory=dict)


class ScreenshotAnalysisResult(BaseModel):
    observed_summary: str
    diagnostic_guidance: str
    reply_text: str
    extracted_evidence: List[VisionEvidenceItem] = Field(default_factory=list)
    suggested_responses: List[str] = Field(default_factory=list)
    presentation: TurnPresentation
    wifi_evidence_hints: Dict[str, bool] = Field(default_factory=dict)
    provider: str
    model_used: str
    image_bytes_received: int


class LiveGroqTurnResult(BaseModel):
    spoken_reply: str
    transcribed_text: Optional[str] = None
    provider: str = "groq"
    model_used: str
    frames_analyzed: int
    image_bytes_received: int


def decode_and_validate_image(
    image_base64: str,
    mime_type: Optional[str] = None,
) -> Tuple[bytes, str, str]:
    """Decode base64 image or data URL, validate MIME + magic bytes, and return (raw_bytes, clean_b64, canonical_mime)."""
    if not image_base64 or not image_base64.strip():
        raise ValueError("Screenshot image data is empty.")

    raw_str = image_base64.strip()
    detected_mime = (mime_type or "image/jpeg").strip().lower()

    if raw_str.startswith("data:"):
        match = re.match(r"^data:([a-zA-Z0-9/+.-]+);base64,(.+)$", raw_str, re.DOTALL)
        if not match:
            raise ValueError("Invalid data URL format for screenshot.")
        detected_mime = match.group(1).strip().lower()
        b64_payload = match.group(2).strip()
    else:
        b64_payload = raw_str

    if detected_mime == "image/jpg":
        detected_mime = "image/jpeg"

    if detected_mime not in ALLOWED_IMAGE_MIME_TYPES:
        raise ValueError(f"Unsupported screenshot image type '{detected_mime}'. Use PNG, JPEG, or WebP.")

    try:
        image_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception as exc:
        raise ValueError("Screenshot payload is not valid base64.") from exc

    if len(image_bytes) < MIN_DECODED_IMAGE_BYTES:
        raise ValueError("Screenshot payload is too small to be a valid image.")
    if len(image_bytes) > MAX_DECODED_IMAGE_BYTES:
        raise ValueError(f"Screenshot exceeds maximum allowed size of {MAX_DECODED_IMAGE_BYTES // (1024 * 1024)} MB.")

    # Verify actual image magic headers so fake/filename-only payloads cannot pass
    is_png = image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    is_jpeg = image_bytes.startswith(b"\xff\xd8\xff")
    is_webp = image_bytes.startswith(b"RIFF") and len(image_bytes) >= 12 and image_bytes[8:12] == b"WEBP"

    if not (is_png or is_jpeg or is_webp):
        raise ValueError("Uploaded bytes do not match a valid PNG, JPEG, or WebP image header.")

    if is_png:
        detected_mime = "image/png"
    elif is_jpeg:
        detected_mime = "image/jpeg"
    elif is_webp:
        detected_mime = "image/webp"

    canonical_b64 = base64.b64encode(image_bytes).decode("ascii")
    return image_bytes, canonical_b64, detected_mime


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Extract the first JSON object from a model response (tolerating optional markdown fences)."""
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return None


def _build_result_from_raw(
    raw_text: str,
    provider: str,
    model_used: str,
    image_bytes_received: int,
) -> ScreenshotAnalysisResult:
    """Parse structured vision JSON (or fallback safely from plain text) into ScreenshotAnalysisResult."""
    parsed_dict = _extract_json_object(raw_text)
    if parsed_dict:
        try:
            payload = VisionModelPayload.model_validate(parsed_dict)
            q_dict = payload.question or {}
            q_text = str(q_dict.get("text") or "Does that match what you're seeing, or would you like to try this next step?").strip()
            q_opts = [str(o).strip() for o in (q_dict.get("options") or []) if str(o).strip()][:4]
            if not q_opts:
                q_opts = ["Try this step", "Share another screenshot", "It's working now"]

            valid_checks: List[TurnCheckItem] = []
            for item in (payload.checks or [])[:3]:
                if isinstance(item, dict) and item.get("title") and item.get("detail"):
                    cmd = item.get("command")
                    valid_checks.append(
                        TurnCheckItem(
                            title=str(item["title"]).strip(),
                            detail=str(item["detail"]).strip(),
                            command=str(cmd).strip() if cmd else None,
                        )
                    )

            summary_clean = (payload.summary or payload.observed_summary).replace("...", "").replace("…", "").strip()
            spoken_clean = sanitize_spoken_sentence(
                payload.spoken or f"{payload.observed_summary} {q_text}",
                max_words=38,
            )

            try:
                presentation = TurnPresentation(
                    spoken=spoken_clean,
                    summary=summary_clean or "Analyzed your shared screenshot.",
                    checks=valid_checks,
                    question=TurnQuestion(text=q_text, options=q_opts),
                )
            except ValidationError:
                presentation = build_fallback_turn_presentation(
                    raw_text=f"{payload.observed_summary}\n\n{payload.diagnostic_guidance}\n\n{q_text}",
                    options=q_opts,
                    summary_hint=summary_clean,
                    checks=[c.model_dump() for c in valid_checks],
                )

            reply_parts = [payload.observed_summary.strip()]
            if payload.diagnostic_guidance and payload.diagnostic_guidance.strip():
                reply_parts.append(payload.diagnostic_guidance.strip())
            reply_parts.append(q_text)
            reply_text = "\n\n".join(p for p in reply_parts if p)

            clean_hints = {
                k: v
                for k, v in (payload.wifi_evidence_hints or {}).items()
                if isinstance(v, bool)
            }

            return ScreenshotAnalysisResult(
                observed_summary=payload.observed_summary.strip(),
                diagnostic_guidance=payload.diagnostic_guidance.strip(),
                reply_text=reply_text,
                extracted_evidence=payload.extracted_evidence[:6],
                suggested_responses=q_opts,
                presentation=presentation,
                wifi_evidence_hints=clean_hints,
                provider=provider,
                model_used=model_used,
                image_bytes_received=image_bytes_received,
            )
        except ValidationError as exc:
            logger.warning(f"Vision JSON schema validation fallback triggered: {exc}")

    # Fallback if vision model returned plain text
    plain = (raw_text or "").strip() or "I received your screenshot, but could not clearly read the technical details."
    default_opts = ["Try suggested step", "Share a closer screenshot", "Still not working"]
    presentation = build_fallback_turn_presentation(
        raw_text=plain,
        options=default_opts,
        summary_hint="Reviewed your shared screenshot for troubleshooting clues.",
    )
    return ScreenshotAnalysisResult(
        observed_summary=presentation.summary,
        diagnostic_guidance=plain,
        reply_text=plain,
        extracted_evidence=[],
        suggested_responses=default_opts,
        presentation=presentation,
        wifi_evidence_hints={},
        provider=provider,
        model_used=model_used,
        image_bytes_received=image_bytes_received,
    )


class ScreenshotVisionAnalyzer:
    """Server-side multimodal screenshot analyzer using configured vision providers."""

    def _build_user_context_prompt(
        self,
        investigation_context: Dict[str, Any],
        current_question: Optional[str] = None,
        user_prompt: Optional[str] = None,
    ) -> str:
        title = investigation_context.get("title") or "Technical Troubleshooting Investigation"
        problem = investigation_context.get("problem_description") or ""
        category = investigation_context.get("category") or "General"
        evidence_lines = investigation_context.get("evidence_summary") or []
        causes_lines = investigation_context.get("causes_summary") or []

        parts = [
            f"Active Investigation: {title} (Category: {category})",
        ]
        if problem:
            parts.append(f"Original Problem: {problem}")
        if evidence_lines:
            parts.append("Known Evidence:\n- " + "\n- ".join(evidence_lines[:8]))
        if causes_lines:
            parts.append("Current Candidate Causes:\n- " + "\n- ".join(causes_lines[:4]))
        if current_question:
            parts.append(f"Current Troubleshooting Question/Step: {current_question}")
        if user_prompt:
            parts.append(f"User's Question/Note with Screenshot: {user_prompt}")
        parts.append(
            "Analyze the attached screenshot image and respond with the strict JSON schema describing what is visible, "
            "extracted evidence, and the exact next troubleshooting step or question."
        )
        return "\n\n".join(parts)

    async def _call_groq_vision(
        self,
        canonical_b64: str,
        mime_type: str,
        prompt_text: str,
    ) -> Tuple[str, str]:
        client = groq_client.get_async_client()
        if not client:
            raise RuntimeError("Groq vision client is not configured.")

        model = settings.GROQ_VISION_MODEL or "qwen/qwen3.8-27b"
        data_url = f"data:{mime_type};base64,{canonical_b64}"

        response = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": VISION_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_text},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
            temperature=0.15,
            max_tokens=1200,
        )
        content = response.choices[0].message.content or ""
        return content, model

    async def _call_gemini_vision(
        self,
        canonical_b64: str,
        mime_type: str,
        prompt_text: str,
    ) -> Tuple[str, str]:
        api_key = (settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not api_key:
            raise RuntimeError("Gemini API key is not configured.")

        model = settings.GEMINI_VISION_MODEL or "gemini-2.5-flash"
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "systemInstruction": {"parts": [{"text": VISION_SYSTEM_PROMPT}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt_text},
                        {"inlineData": {"mimeType": mime_type, "data": canonical_b64}},
                    ],
                }
            ],
            "generationConfig": {
                "temperature": 0.15,
                "maxOutputTokens": 1200,
                "responseMimeType": "application/json",
            },
        }
        async with httpx.AsyncClient(timeout=30.0) as http_client:
            resp = await http_client.post(
                url,
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=body,
            )
        if resp.status_code != 200:
            raise RuntimeError(f"Gemini Vision API returned HTTP {resp.status_code}.")
        data = resp.json()
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
        return text, model

    async def analyze_screenshot(
        self,
        image_base64: str,
        mime_type: Optional[str],
        investigation_context: Dict[str, Any],
        current_question: Optional[str] = None,
        user_prompt: Optional[str] = None,
    ) -> ScreenshotAnalysisResult:
        """Validate screenshot bytes and analyze them using the server's vision-capable model."""
        image_bytes, canonical_b64, canonical_mime = decode_and_validate_image(image_base64, mime_type)
        prompt_text = self._build_user_context_prompt(
            investigation_context=investigation_context,
            current_question=current_question,
            user_prompt=user_prompt,
        )

        errors: List[str] = []

        # 1. Primary: Repo's configured Groq Vision model (qwen/qwen3.8-27b)
        if groq_client.is_configured:
            try:
                raw_text, model_used = await self._call_groq_vision(canonical_b64, canonical_mime, prompt_text)
                return _build_result_from_raw(
                    raw_text=raw_text,
                    provider="groq",
                    model_used=model_used,
                    image_bytes_received=len(image_bytes),
                )
            except Exception as exc:
                logger.warning(f"Groq vision analysis failed: {type(exc).__name__}: {exc}")
                errors.append(f"groq: {type(exc).__name__}")

        # 2. Secondary: Gemini Vision if configured
        gemini_key = (settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY") or "").strip()
        if gemini_key:
            try:
                raw_text, model_used = await self._call_gemini_vision(canonical_b64, canonical_mime, prompt_text)
                return _build_result_from_raw(
                    raw_text=raw_text,
                    provider="gemini",
                    model_used=model_used,
                    image_bytes_received=len(image_bytes),
                )
            except Exception as exc:
                logger.warning(f"Gemini vision analysis failed: {type(exc).__name__}: {exc}")
                errors.append(f"gemini: {type(exc).__name__}")

        raise RuntimeError(
            "Screenshot analysis is currently unavailable. No configured vision provider succeeded"
            + (f" ({', '.join(errors)})." if errors else ".")
        )

    async def transcribe_audio_base64(
        self,
        audio_base64: str,
        audio_mime_type: Optional[str] = "audio/webm",
        voice_lang: str = "en-IN",
    ) -> str:
        """Transcribe a short base64 audio clip using server-side Groq whisper-large-v3-turbo."""
        if not audio_base64 or not audio_base64.strip():
            raise ValueError("Audio payload is empty.")

        raw_str = audio_base64.strip()
        detected_mime = (audio_mime_type or "audio/webm").strip().lower()
        if raw_str.startswith("data:"):
            m = re.match(r"^data:([^;]+)(?:;[^,]+)*;base64,(.+)$", raw_str, re.DOTALL)
            if not m:
                raise ValueError("Invalid audio data URL format.")
            detected_mime = m.group(1).strip().lower()
            b64_data = m.group(2).strip()
        else:
            b64_data = raw_str

        try:
            audio_bytes = base64.b64decode(b64_data, validate=True)
        except Exception as exc:
            raise ValueError("Invalid base64 audio data.") from exc

        if len(audio_bytes) < 512:
            return ""
        if len(audio_bytes) > 4_000_000:
            raise ValueError("Audio clip exceeds 4 MB limit.")

        client = groq_client.get_async_client()
        if not client:
            raise RuntimeError("Groq transcription client is not configured.")

        ext = "webm"
        if "wav" in detected_mime:
            ext = "wav"
        elif "mp4" in detected_mime or "m4a" in detected_mime:
            ext = "m4a"
        elif "ogg" in detected_mime:
            ext = "ogg"
        elif "mpeg" in detected_mime or "mp3" in detected_mime:
            ext = "mp3"

        lang_code = "hi" if (voice_lang or "").lower().startswith("hi") else "en"
        transcription = await client.audio.transcriptions.create(
            file=(f"live_clip.{ext}", audio_bytes, detected_mime),
            model="whisper-large-v3-turbo",
            language=lang_code,
            temperature=0.0,
        )
        text = (getattr(transcription, "text", None) or str(transcription) or "").strip()

        # Filter common Whisper phantom silence artifacts on near-silent clips
        low = re.sub(r"[.!?,\"'\s]+", " ", text.lower()).strip()
        silence_hallucinations = {
            "",
            "thank you",
            "thanks",
            "thanks for watching",
            "thank you for watching",
            "bye",
            "you",
            "subtitle",
            "subtitles",
        }
        if low in silence_hallucinations and len(audio_bytes) < 28_000:
            return ""
        return text

    async def analyze_live_screen_turn(
        self,
        spoken_text: str,
        current_frame_base64: str,
        previous_frame_base64: Optional[str] = None,
        mime_type: Optional[str] = "image/jpeg",
        investigation_context: Optional[Dict[str, Any]] = None,
        current_question: Optional[str] = None,
        voice_lang: str = "en-IN",
        history: Optional[List[Dict[str, str]]] = None,
    ) -> LiveGroqTurnResult:
        """Analyze the latest live screen frame (plus optional earlier frame for change detection) with Groq Vision."""
        cur_bytes, cur_b64, cur_mime = decode_and_validate_image(current_frame_base64, mime_type)
        total_bytes = len(cur_bytes)
        frames_analyzed = 1

        prev_b64: Optional[str] = None
        prev_mime: Optional[str] = None
        if previous_frame_base64:
            try:
                p_bytes, prev_b64, prev_mime = decode_and_validate_image(previous_frame_base64, mime_type)
                total_bytes += len(p_bytes)
                frames_analyzed = 2
            except ValueError:
                prev_b64 = None

        client = groq_client.get_async_client()
        if not client:
            raise RuntimeError("Groq vision client is not configured on the server.")

        lang_rule = (
            "Respond naturally in Hindi (or Hinglish for technical terms) matching the user."
            if (voice_lang or "").lower().startswith("hi")
            else "Respond in clear, natural spoken English."
        )

        system_lines = [
            "You are CLUEZY Live Screen Assist, a real-time hands-free troubleshooting assistant.",
            lang_rule,
            "Reply in 1 to 3 short, plain spoken sentences (maximum 45 words). Never use markdown, bullet lists, asterisks, or raw URLs.",
            "Ground your reply directly in what is visible on the LATEST live screen image.",
            "If two images are provided, Image 1 is the earlier screen and Image 2 is the current live screen — specifically describe what changed or whether the fix worked when asked.",
        ]
        if investigation_context:
            if investigation_context.get("title"):
                system_lines.append(f"Active Investigation: {investigation_context['title']}")
            if investigation_context.get("problem_description"):
                system_lines.append(f"Original Problem: {investigation_context['problem_description']}")
            ev = investigation_context.get("evidence_summary") or []
            if ev:
                system_lines.append("Known Evidence: " + "; ".join(ev[:6]))
        if current_question:
            system_lines.append(f"Current Troubleshooting Step: {current_question}")

        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": "\n".join(system_lines)},
        ]

        # Include up to last 4 recent live turns for conversational continuity
        for turn in (history or [])[-4:]:
            role = turn.get("role")
            text = (turn.get("text") or "").strip()
            if role in ("user", "assistant") and text:
                messages.append({"role": role, "content": text})

        user_content: List[Dict[str, Any]] = []
        if prev_b64 and prev_mime:
            user_content.append(
                {
                    "type": "text",
                    "text": (
                        f"Image 1 is the earlier shared screen. Image 2 is the current live screen right now.\n"
                        f"User asks: {spoken_text.strip()}"
                    ),
                }
            )
            user_content.append({"type": "image_url", "image_url": {"url": f"data:{prev_mime};base64,{prev_b64}"}})
            user_content.append({"type": "image_url", "image_url": {"url": f"data:{cur_mime};base64,{cur_b64}"}})
        else:
            user_content.append(
                {
                    "type": "text",
                    "text": f"Here is the user's current live shared screen.\nUser asks: {spoken_text.strip()}",
                }
            )
            user_content.append({"type": "image_url", "image_url": {"url": f"data:{cur_mime};base64,{cur_b64}"}})

        messages.append({"role": "user", "content": user_content})

        errors: List[str] = []

        # 1. PRIMARY: Groq Vision (qwen/qwen3.8-27b)
        if groq_client.is_configured:
            try:
                model = settings.GROQ_VISION_MODEL or "qwen/qwen3.8-27b"
                response = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                    temperature=0.2,
                    max_tokens=220,
                )
                raw_reply = (response.choices[0].message.content or "").strip()
                spoken = sanitize_spoken_sentence(raw_reply, max_words=50)
                return LiveGroqTurnResult(
                    spoken_reply=spoken,
                    provider="groq",
                    model_used=model,
                    frames_analyzed=frames_analyzed,
                    image_bytes_received=total_bytes,
                )
            except Exception as exc:
                logger.warning(f"Groq Live screen turn failed, trying Gemini fallback: {type(exc).__name__}: {exc}")
                errors.append(f"groq: {type(exc).__name__}")

        # 2. FALLBACK: Gemini Vision if configured on the server
        gemini_key = (settings.GEMINI_API_KEY or os.environ.get("GEMINI_API_KEY") or "").strip()
        if gemini_key:
            try:
                g_model = settings.GEMINI_VISION_MODEL or "gemini-2.5-flash"
                g_url = f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent"
                g_parts: List[Dict[str, Any]] = [{"text": user_content[0]["text"]}]
                if prev_b64 and prev_mime:
                    g_parts.append({"inlineData": {"mimeType": prev_mime, "data": prev_b64}})
                g_parts.append({"inlineData": {"mimeType": cur_mime, "data": cur_b64}})
                g_body = {
                    "systemInstruction": {"parts": [{"text": "\n".join(system_lines)}]},
                    "contents": [{"role": "user", "parts": g_parts}],
                    "generationConfig": {"temperature": 0.2, "maxOutputTokens": 220},
                }
                async with httpx.AsyncClient(timeout=25.0) as http_client:
                    g_resp = await http_client.post(
                        g_url,
                        headers={"x-goog-api-key": gemini_key, "Content-Type": "application/json"},
                        json=g_body,
                    )
                if g_resp.status_code != 200:
                    raise RuntimeError(f"Gemini Vision HTTP {g_resp.status_code}")
                g_data = g_resp.json()
                cands = g_data.get("candidates") or []
                out_parts = cands[0].get("content", {}).get("parts", []) if cands else []
                raw_reply = "".join(p.get("text", "") for p in out_parts if isinstance(p, dict)).strip()
                spoken = sanitize_spoken_sentence(raw_reply, max_words=50)
                return LiveGroqTurnResult(
                    spoken_reply=spoken,
                    provider="gemini",
                    model_used=g_model,
                    frames_analyzed=frames_analyzed,
                    image_bytes_received=total_bytes,
                )
            except Exception as exc:
                logger.warning(f"Gemini Live turn fallback failed: {type(exc).__name__}: {exc}")
                errors.append(f"gemini: {type(exc).__name__}")

        raise RuntimeError(
            "Live screen analysis failed across Groq and Gemini"
            + (f" ({', '.join(errors)})." if errors else ".")
        )


vision_analyzer = ScreenshotVisionAnalyzer()
