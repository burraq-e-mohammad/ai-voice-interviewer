"""Shared test setup (pytest loads this file automatically).

Tests replace the real Whisper, Gemini/Groq, and Piper engines with tiny fakes
so the full suite runs offline in milliseconds.
"""

import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_auth_service, get_pipeline, get_rate_limiter
from app.core.rate_limit import RateLimiter
from app.main import app
from app.models.schemas import CandidateProfile, InterviewAction, InterviewTurnReply, Message
from app.services.auth import AuthService
from app.services.memory import ConversationMemory
from app.services.pipeline import VoiceChatPipeline

FAKE_AUDIO = b"RIFF fake wav data"
FAKE_REPLY_AUDIO = b"RIFF fake reply audio"


class FakeSTT:
    def __init__(self, text: str = "Hello interviewer") -> None:
        self.text = text
        self.calls: list[bytes] = []

    def transcribe(self, audio_bytes: bytes) -> str:
        self.calls.append(audio_bytes)
        return self.text


class FakeLLM:
    def __init__(
        self,
        opening: str = "Welcome! Tell me about yourself.",
        reply: str = "Can you walk through that system's scaling bottlenecks?",
        score: str = "8.5/10",
        report: str = "## Candidate Score: 8.5/10\nStrong system design.",
    ) -> None:
        self.opening = opening
        self.reply = reply
        self.action: InterviewAction = "advance"
        self.score = score
        self.report = report
        self.opening_calls: list[tuple[CandidateProfile, int]] = []
        self.calls: list[tuple[str, list[Message], CandidateProfile | None, int, int]] = []
        self.evaluate_calls: list[tuple[CandidateProfile, list[Message]]] = []

    def generate_opening_question(self, profile: CandidateProfile, max_turns: int) -> str:
        self.opening_calls.append((profile, max_turns))
        return self.opening

    def generate_reply(
        self,
        user_text: str,
        history: list[Message] | None = None,
        profile: CandidateProfile | None = None,
        turn: int = 1,
        max_turns: int = 20,
    ) -> InterviewTurnReply:
        self.calls.append((user_text, list(history or []), profile, turn, max_turns))
        return InterviewTurnReply(text=self.reply, action=self.action)

    def evaluate_interview(
        self, profile: CandidateProfile, history: list[Message]
    ) -> tuple[str, str]:
        self.evaluate_calls.append((profile, list(history)))
        return self.score, self.report


class FakeTTS:
    def synthesize(self, text: str) -> bytes:
        return FAKE_REPLY_AUDIO


@pytest.fixture
def fake_stt() -> FakeSTT:
    return FakeSTT()


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def pipeline(fake_stt: FakeSTT, fake_llm: FakeLLM) -> VoiceChatPipeline:
    return VoiceChatPipeline(
        stt=fake_stt,
        llm=fake_llm,
        tts=FakeTTS(),
        memory=ConversationMemory(max_turns=20, max_sessions=100),
        max_turns=20,
    )


@pytest.fixture
def client(
    pipeline: VoiceChatPipeline,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """A test client whose app uses the fake pipeline and a fresh rate limiter."""
    monkeypatch.setattr("app.services.auth.PASSWORD_ITERATIONS", 10_000)
    auth_service = AuthService(
        database_path=tmp_path / "auth.sqlite3",
        session_ttl_seconds=3600,
    )
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    app.dependency_overrides[get_auth_service] = lambda: auth_service
    app.dependency_overrides[get_rate_limiter] = lambda: RateLimiter(100, 60)
    test_client = TestClient(app, raise_server_exceptions=False)
    response = test_client.post(
        "/auth/register",
        json={
            "name": "Test Candidate",
            "email": "candidate@example.com",
            "password": "a-strong-test-password",
        },
    )
    assert response.status_code == 201
    yield test_client
    app.dependency_overrides.clear()

