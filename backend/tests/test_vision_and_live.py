"""Tests for on-demand screenshot vision analysis and Gemini Live ephemeral token issuance."""

import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image, ImageDraw

from app.ai.gemini_live import LiveTokenResponse
from app.ai.vision import ScreenshotAnalysisResult, VisionEvidenceItem, decode_and_validate_image
from app.schemas.message import TurnCheckItem, TurnPresentation, TurnQuestion


def _make_test_png_b64(text: str = "ERR: DNS_PROBE_FINISHED_NXDOMAIN") -> tuple[str, int]:
    img = Image.new("RGB", (320, 100), "white")
    draw = ImageDraw.Draw(img)
    draw.text((12, 40), text, fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    return base64.b64encode(raw).decode("ascii"), len(raw)


def test_decode_and_validate_image_accepts_real_png_and_rejects_fake():
    b64, raw_len = _make_test_png_b64()
    decoded, canonical_b64, mime = decode_and_validate_image(f"data:image/png;base64,{b64}", "image/png")
    assert len(decoded) == raw_len
    assert mime == "image/png"
    assert canonical_b64 == b64

    # Reject non-image text pretending to be base64 PNG (filename-only / corrupt bytes)
    fake_b64 = base64.b64encode(b"this is definitely not a valid png header" * 3).decode("ascii")
    with pytest.raises(ValueError, match="valid PNG, JPEG, or WebP"):
        decode_and_validate_image(fake_b64, "image/png")


@pytest.mark.asyncio
async def test_screenshot_analysis_updates_active_investigation_and_returns_presentation(client):
    # 1. Create anonymous session + Wi-Fi investigation
    sess_resp = await client.post("/api/v1/sessions", json={})
    assert sess_resp.status_code == 200
    token = sess_resp.json()["data"]["session_token"]
    headers = {"X-Session-Token": token}

    inv_resp = await client.post(
        "/api/v1/investigations",
        headers=headers,
        json={"problem_description": "My Wi-Fi is connected but websites won't open on Windows."},
    )
    assert inv_resp.status_code == 201
    ref_id = inv_resp.json()["data"]["reference_id"]

    b64, raw_len = _make_test_png_b64("Reply from 1.1.1.1: bytes=32 time=14ms")

    mocked_result = ScreenshotAnalysisResult(
        observed_summary="Command Prompt shows successful ICMP replies from 1.1.1.1.",
        diagnostic_guidance="Because 1.1.1.1 replies, your router and ISP link work, pointing strongly to DNS.",
        reply_text="I see successful ping replies from 1.1.1.1. That isolates the problem to DNS resolution. Should we switch DNS to 8.8.8.8?",
        extracted_evidence=[
            VisionEvidenceItem(
                category="network",
                key="Command Prompt Output",
                value="Reply from 1.1.1.1: bytes=32 time=14ms",
                confidence=0.95,
            )
        ],
        suggested_responses=["Switch DNS to 8.8.8.8", "Run ipconfig /flushdns"],
        presentation=TurnPresentation(
            spoken="I see ping replies from 1.1.1.1 on your screen, so DNS is the issue. Ready to switch DNS to 8.8.8.8?",
            summary="Direct ping to 1.1.1.1 succeeded in screenshot, isolating DNS resolution failure.",
            checks=[
                TurnCheckItem(
                    title="Flush DNS cache",
                    detail="Run the DNS flush command in Command Prompt.",
                    command="ipconfig /flushdns",
                )
            ],
            question=TurnQuestion(
                text="Ready to change DNS to 8.8.8.8?",
                options=["Switch DNS to 8.8.8.8", "Run ipconfig /flushdns"],
            ),
        ),
        wifi_evidence_hints={"ip_reachable": True},
        provider="groq",
        model_used="qwen/qwen3.8-27b",
        image_bytes_received=raw_len,
    )

    with patch("app.services.investigation_service.vision_analyzer.analyze_screenshot", new=AsyncMock(return_value=mocked_result)) as mock_analyze:
        resp = await client.post(
            f"/api/v1/investigations/{ref_id}/screenshot",
            headers=headers,
            json={
                "image_base64": f"data:image/png;base64,{b64}",
                "mime_type": "image/png",
                "user_prompt": "Here is my command prompt window",
                "current_question": "Does 1.1.1.1 reply?",
                "filename": "cmd-ping.png",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["image_bytes_received"] == raw_len
    assert body["provider"] == "groq"
    assert body["model_used"] == "qwen/qwen3.8-27b"
    mock_analyze.assert_awaited_once()
    call_kwargs = mock_analyze.await_args.kwargs
    assert b64 in call_kwargs["image_base64"]
    assert call_kwargs["current_question"] == "Does 1.1.1.1 reply?"

    # Verify investigation messages & visual evidence & deterministic cause update
    inv_data = body["investigation"]
    last_msg = inv_data["messages"][-1]
    assert last_msg["sender"] == "assistant"
    assert last_msg["presentation"]["spoken"].startswith("I see ping replies from 1.1.1.1")
    ev_keys = [e["key"] for e in inv_data["evidence"]]
    assert "Command Prompt Output" in ev_keys
    assert any(e["source"] == "screenshot_vision" for e in inv_data["evidence"])


@pytest.mark.asyncio
async def test_live_token_requires_session_and_issues_short_lived_token(client):
    # 1. Reject unauthenticated requests
    unauth = await client.post("/api/v1/live/token", json={})
    assert unauth.status_code == 401

    # 2. Valid anonymous session succeeds when Gemini token service issues ephemeral token
    sess_resp = await client.post("/api/v1/sessions", json={})
    token = sess_resp.json()["data"]["session_token"]
    headers = {"X-Session-Token": token}

    inv_resp = await client.post(
        "/api/v1/investigations",
        headers=headers,
        json={"problem_description": "Wi-Fi is connected on laptop but websites fail to open."},
    )
    ref_id = inv_resp.json()["data"]["reference_id"]

    mock_token = LiveTokenResponse(
        token="auth_tokens/ephemeral_test_12345",
        ws_url="wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained",
        model="models/gemini-2.5-flash-native-audio-preview-12-2025",
        expires_at="2026-12-11T19:00:00Z",
        new_session_expires_at="2026-12-11T18:31:00Z",
        frame_rate_hz=1.0,
        system_instruction="Seeded instruction",
        investigation_reference_id=ref_id,
    )

    with patch("app.api.v1.endpoints.live.gemini_live_service.create_ephemeral_token", new=AsyncMock(return_value=mock_token)) as mock_create:
        resp = await client.post(
            "/api/v1/live/token",
            headers=headers,
            json={"investigation_id": ref_id, "current_question": "Does 1.1.1.1 open?", "voice_lang": "en-IN"},
        )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["token"] == "auth_tokens/ephemeral_test_12345"
    assert "BidiGenerateContentConstrained" in data["ws_url"]
    assert data["frame_rate_hz"] == 1.0
    assert data["investigation_reference_id"] == ref_id
    # Confirm active investigation context was passed into the Live session seeder
    ctx = mock_create.await_args.kwargs["investigation_context"]
    assert ctx["reference_id"] == ref_id
    assert "Wi-Fi" in ctx["problem_description"]


@pytest.mark.asyncio
async def test_groq_live_turn_requires_auth_and_diffs_two_frames(client):
    from app.ai.vision import LiveGroqTurnResult

    unauth = await client.post(
        "/api/v1/live/groq-turn",
        json={"spoken_text": "What changed?", "current_frame_base64": "x" * 40},
    )
    assert unauth.status_code == 401

    sess_resp = await client.post("/api/v1/sessions", json={})
    headers = {"X-Session-Token": sess_resp.json()["data"]["session_token"]}

    b64_prev, len_prev = _make_test_png_b64("DNS = Automatic - No Internet")
    b64_curr, len_curr = _make_test_png_b64("DNS = 8.8.8.8 - Connected")

    mock_res = LiveGroqTurnResult(
        spoken_reply="Your DNS changed to 8.8.8.8 and the connection status now shows Connected.",
        provider="groq",
        model_used="qwen/qwen3.8-27b",
        frames_analyzed=2,
        image_bytes_received=len_prev + len_curr,
    )

    with patch("app.api.v1.endpoints.live.vision_analyzer.analyze_live_screen_turn", new=AsyncMock(return_value=mock_res)) as mock_turn:
        resp = await client.post(
            "/api/v1/live/groq-turn",
            headers=headers,
            json={
                "spoken_text": "What changed?",
                "previous_frame_base64": f"data:image/png;base64,{b64_prev}",
                "current_frame_base64": f"data:image/png;base64,{b64_curr}",
                "mime_type": "image/png",
                "voice_lang": "en-IN",
            },
        )

    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["provider"] == "groq"
    assert body["frames_analyzed"] == 2
    assert "8.8.8.8" in body["spoken_reply"]
    mock_turn.assert_awaited_once()

    # Also verify audio_base64 transcription path (Groq Whisper -> Groq Vision)
    fake_audio_b64 = base64.b64encode(b"\x1a\x45\xdf\xa3" + b"\x00" * 1024).decode("ascii")
    with patch("app.api.v1.endpoints.live.vision_analyzer.transcribe_audio_base64", new=AsyncMock(return_value="Did that fix it?")) as mock_tx, \
         patch("app.api.v1.endpoints.live.vision_analyzer.analyze_live_screen_turn", new=AsyncMock(return_value=mock_res)) as mock_turn2:
        resp_audio = await client.post(
            "/api/v1/live/groq-turn",
            headers=headers,
            json={
                "audio_base64": f"data:audio/webm;base64,{fake_audio_b64}",
                "audio_mime_type": "audio/webm",
                "previous_frame_base64": f"data:image/png;base64,{b64_prev}",
                "current_frame_base64": f"data:image/png;base64,{b64_curr}",
                "mime_type": "image/png",
            },
        )
    assert resp_audio.status_code == 200
    body_audio = resp_audio.json()["data"]
    assert body_audio["transcribed_text"] == "Did that fix it?"
    assert "8.8.8.8" in body_audio["spoken_reply"]
    mock_tx.assert_awaited_once()
    mock_turn2.assert_awaited_once()
