"""Unit tests for the STT, LLM and TTS service wrappers.

Each service accepts an optional fake engine/client in its constructor, so we
test our wrapper logic (error handling, formatting, prompt assembly) offline.
"""

import io
import wave
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.errors import (
    InvalidAudioError,
    LLMServiceError,
    NoSpeechDetectedError,
    SpeechSynthesisError,
)
from app.models.schemas import CandidateProfile, Message
from app.services.llm import LLMService
from app.services.stt import SpeechToText
from app.services.tts import TextToSpeech

# --- Speech-to-Text -----------------------------------------------------------


class FakeWhisperModel:
    """Mimics faster_whisper.WhisperModel.transcribe(): returns (segments, info)."""

    def __init__(self, texts: list[str] | None = None, error: Exception | None = None) -> None:
        self.texts = texts or []
        self.error = error

    def transcribe(self, audio: Any, **kwargs: Any) -> tuple[Any, None]:
        if self.error:
            raise self.error
        return (SimpleNamespace(text=t) for t in self.texts), None


def test_stt_joins_segments_into_one_string() -> None:
    stt = SpeechToText("base", model=FakeWhisperModel([" Hello", " world. "]))

    assert stt.transcribe(b"audio") == "Hello world."


def test_stt_raises_when_no_speech() -> None:
    stt = SpeechToText("base", model=FakeWhisperModel([]))

    with pytest.raises(NoSpeechDetectedError):
        stt.transcribe(b"audio")


def test_stt_wraps_decoding_errors() -> None:
    stt = SpeechToText("base", model=FakeWhisperModel(error=ValueError("corrupt file")))

    with pytest.raises(InvalidAudioError):
        stt.transcribe(b"not audio")


# --- LLM ----------------------------------------------------------------------


class FakeChatClient:
    """Mimics the OpenAI-compatible `client.chat.completions.create(...)` interface."""

    def __init__(
        self,
        reply: str | None = "ACTION: ADVANCE\nTell me about your architecture.",
        error: Exception | None = None,
    ) -> None:
        self.last_request: dict[str, Any] = {}
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self._reply = reply
        self._error = error

    def _create(self, **kwargs: Any) -> Any:
        self.last_request = kwargs
        if self._error:
            raise self._error
        message = SimpleNamespace(content=self._reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def make_llm(client: FakeChatClient) -> LLMService:
    return LLMService(api_key="x", model="test-model", provider="gemini", client=client)


def test_llm_sends_profile_history_and_candidate_answer() -> None:
    client = FakeChatClient(reply="ACTION: ADVANCE\nTell me about your architecture.")
    profile = CandidateProfile(name="Alex", position="Data Engineer", company="Stripe")
    history = [Message("assistant", "Welcome!"), Message("user", "Thanks")]

    reply = make_llm(client).generate_reply("I built ETL pipelines.", history=history, profile=profile)

    assert reply.text == "Tell me about your architecture."
    assert reply.action == "advance"
    assert client.last_request["model"] == "test-model"
    messages = client.last_request["messages"]
    assert messages[0]["role"] == "system"
    assert "Stripe" in messages[0]["content"]
    assert messages[1:] == [
        {"role": "assistant", "content": "Welcome!"},
        {"role": "user", "content": "Thanks"},
        {"role": "user", "content": "I built ETL pipelines."},
    ]


def test_llm_wraps_api_errors_without_leaking_details() -> None:
    client = FakeChatClient(error=RuntimeError("401 invalid key secret_token_123"))

    with pytest.raises(LLMServiceError) as exc_info:
        make_llm(client).generate_reply("Hi")

    assert "secret_token_123" not in exc_info.value.message


def test_llm_strips_hidden_reasoning_and_markdown_symbols() -> None:
    client = FakeChatClient(
        reply="ACTION: ADVANCE\n<think>\nReasoning...\n</think>\n\n**Great point.** How did you *scale* it?"
    )

    assert make_llm(client).generate_reply("Scale?").text == "Great point. How did you scale it?"


def test_llm_rejects_empty_reply() -> None:
    with pytest.raises(LLMServiceError):
        make_llm(FakeChatClient(reply="ACTION: ADVANCE\n   ")).generate_reply("Hi")


def test_llm_accepts_explicit_pass_and_advances_question() -> None:
    client = FakeChatClient(
        reply="ACTION: ADVANCE\nNo problem. What did you learn from the project?"
    )
    history = [Message("assistant", "How did you handle the outage?")]

    reply = make_llm(client).generate_reply(
        "I don't know about that.",
        history=history,
        turn=1,
        max_turns=12,
    )

    assert reply.action == "advance"
    assert "CANDIDATE PASSED ON THE PENDING QUESTION" in client.last_request["messages"][0]["content"]


def test_llm_does_not_treat_a_partial_answer_as_an_explicit_pass() -> None:
    client = FakeChatClient(reply="ACTION: ADVANCE\nI would first inspect the service logs.")
    history = [Message("assistant", "How did you handle the outage?")]

    make_llm(client).generate_reply(
        "I am not sure, but I would inspect the service logs.",
        history=history,
        turn=1,
    )

    prompt = client.last_request["messages"][0]["content"]
    assert "CURRENT PENDING QUESTION" in prompt
    assert "CANDIDATE PASSED ON THE PENDING QUESTION" not in prompt


def test_llm_reasks_without_actioning_a_new_question() -> None:
    client = FakeChatClient(
        reply="ACTION: REASK\nComing back to my question: how did you handle the outage?"
    )
    history = [Message("assistant", "How did you handle the outage?")]

    reply = make_llm(client).generate_reply(
        "Could you repeat the question?", history=history, turn=1
    )

    assert reply.action == "reask"


def test_llm_rejects_responses_without_control_metadata() -> None:
    client = FakeChatClient(reply="Let's move on. What did you learn?")

    with pytest.raises(LLMServiceError, match="valid response"):
        make_llm(client).generate_reply("I built a service.")


def test_llm_opening_falls_back_gracefully_on_error() -> None:
    client = FakeChatClient(error=RuntimeError("network blip"))
    profile = CandidateProfile(name="Jordan", position="Backend Engineer", company="Linear")

    opening = make_llm(client).generate_opening_question(profile, max_turns=20)

    assert "Jordan" in opening
    assert "Linear" in opening


def test_llm_evaluate_extracts_numeric_score() -> None:
    client = FakeChatClient(reply="## Candidate Score: 9.2/10\n\nExcellent clarity.")
    profile = CandidateProfile(name="Jordan", position="Backend Engineer", company="Linear")

    score, report = make_llm(client).evaluate_interview(profile, [Message("user", "My answer")])

    assert score == "9.2/10"
    assert "Excellent clarity." in report


def test_llm_evaluation_groups_reask_attempts_under_one_question() -> None:
    client = FakeChatClient(reply="## Candidate Score: 7/10\nGood recovery.")
    profile = CandidateProfile(name="Jordan", position="Backend Engineer", company="Linear")
    history = [
        Message("assistant", "How did you handle the outage?"),
        Message("user", "I am not sure."),
        Message(
            "assistant",
            "Coming back to the outage question.",
            question_action="reask",
        ),
        Message("user", "I would check the service logs."),
        Message(
            "assistant",
            "Thanks. How do you prevent a recurrence?",
            question_action="advance",
        ),
        Message("user", "Add monitoring and an alert."),
    ]

    make_llm(client).evaluate_interview(profile, history)

    evaluation_request = "\n".join(
        message["content"] for message in client.last_request["messages"]
    )
    assert evaluation_request.count("### Question 1:") == 1
    assert evaluation_request.count("### Question 2:") == 1
    assert "I am not sure." in evaluation_request
    assert "I would check the service logs." in evaluation_request


def test_llm_prompt_includes_distraction_and_reask_directive() -> None:
    profile = CandidateProfile(name="Jordan", position="Backend Engineer", company="Stripe")
    llm = make_llm(FakeChatClient())

    prompt = llm.build_interviewer_prompt(
        profile,
        turn=3,
        max_turns=20,
        last_question="How do you handle idempotency in payment webhooks?",
    )

    assert "HANDLING DISTRACTIONS, WRONG INFORMATION & EVASIONS" in prompt
    assert "DO NOT CHANGE THE QUESTION" in prompt
    assert "RE-ASK THE SAME QUESTION" in prompt
    assert "How do you handle idempotency in payment webhooks?" in prompt


def test_llm_prompt_uses_realistic_company_and_role_aware_stages() -> None:
    profile = CandidateProfile(
        name="Jordan",
        position="Backend Engineer",
        company="Acme Payments",
        job_description="Build reliable payment services and distributed APIs.",
        skills="Python, distributed systems, payment processing",
    )
    llm = make_llm(FakeChatClient())
    expected_stages = {
        1: "OPENING AND RELEVANT EXPERIENCE",
        2: "RESUME PROJECT DEEP-DIVE",
        4: "CORE ROLE AND DOMAIN COMPETENCIES",
        8: "APPLIED ROLE-SPECIFIC SCENARIO",
        10: "BEHAVIORAL AND COLLABORATION",
        11: "JUDGMENT AND ROLE-SPECIFIC OWNERSHIP",
        12: "FINAL ROLE-CRITICAL COMPETENCY",
    }

    for question_number, stage in expected_stages.items():
        prompt = llm.build_interviewer_prompt(
            profile,
            turn=question_number if question_number == 1 else question_number - 1,
            max_turns=12,
            last_question=None if question_number == 1 else f"Question {question_number - 1}?",
        )

        assert (
            f"The next new question is #{question_number} of 12 and belongs "
            f"to this stage: {stage}."
        ) in prompt
        assert "Build reliable payment services and distributed APIs." in prompt

    assert "do not infer facts from the name alone" in prompt.lower()
    assert "private or authentic interview archive" in prompt.lower()
    assert "exactly five resume-project questions" not in prompt.lower()


def test_llm_generate_reply_injects_last_assistant_question_into_prompt() -> None:
    client = FakeChatClient()
    profile = CandidateProfile(name="Jordan", position="Backend Engineer", company="Stripe")
    history = [
        Message("assistant", "Welcome! Let's begin."),
        Message("user", "Thank you, ready."),
        Message("assistant", "How would you design a distributed rate limiter?"),
    ]

    make_llm(client).generate_reply(
        "Did you know that computers run on steam power?",
        history=history,
        profile=profile,
        turn=2,
    )

    system_prompt = client.last_request["messages"][0]["content"]
    assert "CURRENT PENDING QUESTION" in system_prompt
    assert "How would you design a distributed rate limiter?" in system_prompt
    assert "RE-ASK THIS EXACT QUESTION" in system_prompt


# --- Text-to-Speech -----------------------------------------------------------


class FakePiperVoice:
    """Mimics piper.PiperVoice.synthesize_wav(): writes 0.1s of silence."""

    def __init__(self) -> None:
        self.spoken_texts: list[str] = []

    def synthesize_wav(self, text: str, wav_file: wave.Wave_write) -> None:
        self.spoken_texts.append(text)
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(22050)
        wav_file.writeframes(b"\x00\x00" * 2205)


def test_tts_returns_a_valid_wav_file() -> None:
    tts = TextToSpeech("unused.onnx", voice=FakePiperVoice())

    audio = tts.synthesize("Hello there")

    with wave.open(io.BytesIO(audio), "rb") as wav_file:
        assert wav_file.getframerate() == 22050
        assert wav_file.getnframes() == 2205


def test_tts_normalizes_markdown_and_punctuation() -> None:
    fake_voice = FakePiperVoice()
    tts = TextToSpeech("unused.onnx", voice=fake_voice)

    tts.synthesize("**Hello** — it’s `ready`!")

    assert fake_voice.spoken_texts == ["Hello , it's ready!"]


def test_tts_rejects_empty_text() -> None:
    tts = TextToSpeech("unused.onnx", voice=FakePiperVoice())

    with pytest.raises(SpeechSynthesisError):
        tts.synthesize("   ")


def test_tts_missing_voice_file_gives_helpful_error() -> None:
    with pytest.raises(FileNotFoundError, match="download_voice"):
        TextToSpeech("models/does-not-exist.onnx")

