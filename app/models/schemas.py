"""Data shapes used across the AI Voice Interviewer application."""

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator

Role = Literal["system", "user", "assistant"]
InterviewAction = Literal["reask", "advance", "complete"]


@dataclass(frozen=True)
class Message:
    """One message in a conversation. `frozen=True` makes it read-only."""

    role: Role
    content: str
    question_action: InterviewAction | None = None

    def to_dict(self) -> dict[str, str]:
        """Convert to the standard dict format accepted by LLM chat APIs."""
        return {"role": self.role, "content": self.content}


@dataclass(frozen=True)
class ChatResult:
    """Everything the pipeline produced for one voice turn."""

    transcript: str  # what the candidate said (STT output)
    reply_text: str  # what the interviewer replied (LLM output)
    reply_audio: bytes  # the spoken response as WAV audio (TTS output)
    turn: int = 1
    max_turns: int = 12
    is_complete: bool = False


@dataclass(frozen=True)
class InterviewTurnReply:
    text: str
    action: InterviewAction


class CandidateProfile(BaseModel):
    """Candidate background, target role specifications, job description, and parsed resume."""

    name: str = Field(default="Candidate", max_length=150)
    level: str = Field(default="Senior", max_length=100)
    position: str = Field(default="Software Engineer", max_length=200)
    company: str = Field(default="Google", max_length=200)
    job_description: str = Field(default="", max_length=40000)
    resume_text: str = Field(default="", max_length=40000)
    experience: str = Field(default="", max_length=10000)
    skills: str = Field(default="", max_length=10000)


class ParseResumeResponse(BaseModel):
    """Extracted text and summary statistics from an uploaded resume file."""

    filename: str
    resume_text: str
    char_count: int
    word_count: int


class StartInterviewRequest(BaseModel):
    """Payload to initiate an interview session with candidate profile."""

    profile: CandidateProfile


class StartInterviewResponse(BaseModel):
    """Initial session response with opening question and spoken greeting."""

    session_id: str
    opening_text: str
    opening_audio_base64: str
    turn: int
    max_turns: int


class EvaluationRequest(BaseModel):
    """Payload to request performance evaluation for a completed session."""

    session_id: str = Field(min_length=1, max_length=64)


class EvaluationResponse(BaseModel):
    """Full candidate performance critique and quantitative score."""

    session_id: str
    score: str
    feedback_markdown: str
    candidate_name: str
    position: str
    company: str


class RegisterRequest(BaseModel):
    """New account details."""

    name: str = Field(min_length=1, max_length=150)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=128)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Name cannot be empty.")
        return normalized

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
            raise ValueError("Enter a valid email address.")
        return normalized


class LoginRequest(BaseModel):
    """Existing account credentials."""

    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        normalized = value.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
            raise ValueError("Enter a valid email address.")
        return normalized


class AuthenticatedUserResponse(BaseModel):
    """Public identity fields returned after authentication."""

    id: int
    name: str
    email: str


class AuthSessionResponse(BaseModel):
    """Successful authentication response."""

    user: AuthenticatedUserResponse


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail
