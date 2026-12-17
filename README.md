# BurraqBolt Solutions — Interview Studio

An interactive, hands-free voice interview simulator powered by **Faster-Whisper** (local Speech-to-Text), **Google Gemini** (`gemini-3.5-flash-lite`, with optional Groq fallback), and **Piper** (offline neural Text-to-Speech), served with **FastAPI** and a vanilla HTML/CSS/JS web client.

```
🎤 Candidate Voice ──► Faster-Whisper STT ──► Gemini Interviewer ──► Piper TTS ──► 🔊 Spoken Question
                         (local CPU)          (resume + JD + role)    (offline WAV)
```

---

## ✨ Features

- **Hands-Free Voice Client:** Web Audio waveform visualizer, automatic silence detection (VAD), barge-in reply interruption, and dual countdown timers (`30:00` total interview / `02:00` per question).
- **Resume Parsing & Candidate Profiling:** Upload a **PDF, DOCX, or TXT** resume alongside candidate name, seniority level (`Junior` to `Lead / Staff`), target company, skills, and job description.
- **Structured Multi-Turn Interview:** Conducts up to `12` adaptive rounds (configurable via `MAX_INTERVIEW_TURNS`), progressing from relevant experience to role-specific skills, applied scenarios, and behavioral judgment. Re-asks keep the same question number; an explicit pass advances without consuming an extra question.
- **Automated Performance Scorecard:** Generates an end-of-session Markdown assessment with an overall `X.X/10` score, executive summary, strengths, technical gaps, and coaching tips.
- **Personal Accounts:** Sign up and sign in with email/password or Google OAuth, backed by persistent SQLite accounts and secure, expiring browser sessions.
- **Branded Product UI:** Responsive light and dark themes, candidate setup, live interview, and scorecard screens.
- **Built-In API Guardrails:** Audio MIME-type allow-list, upload size cap (`15 MB`), per-IP sliding-window rate limiting, and sanitized error responses.

---

## 🚀 Quick Start

### 1. Prerequisites
- Python `3.11+`
- A Google Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey) (or a Groq API key if using `LLM_PROVIDER=groq`)

### 2. Setup
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
python scripts/download_voice.py          # Downloads Piper voice into models/

copy .env.example .env                    # macOS / Linux: cp .env.example .env
# Edit .env and set GEMINI_API_KEY
```

### 3. Start the Backend API
```bash
uvicorn app.main:app --port 8000
```
The API runs at `http://localhost:8000` (interactive Swagger docs at `http://localhost:8000/docs`).

### 4. Start the Web Client
In a second terminal:
```bash
python -m http.server 5500 --directory client
```
Open **`http://localhost:5500/#/sign-up`** in Chrome or Edge to create an account. Sign in at **`http://localhost:5500/#/sign-in`**, then start an interview from Interview Studio. Allow microphone access when prompted.

User accounts and session tokens are stored in the ignored `data/auth.sqlite3` database. Set `AUTH_COOKIE_SECURE=true` when serving the API over HTTPS.

To enable Google sign-in, create a Google OAuth client for a web application. Add `http://localhost:5500` as an authorized JavaScript origin and `http://localhost:8000/auth/google/callback` as an authorized redirect URI. Put the client ID and secret in `.env` as `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET`. Never commit or share the client secret.

---

## 🛠️ API Endpoints

| Method & Path | Purpose |
| :--- | :--- |
| `POST /auth/register` | Creates a user account and an HttpOnly browser session. |
| `POST /auth/login` | Authenticates an existing user and starts a browser session. |
| `GET /auth/me` | Returns the signed-in user for the client route guard. |
| `POST /auth/logout` | Revokes the current browser session. |
| `GET /auth/google/start` | Begins Google OAuth sign-in and validates the callback state. |
| `GET /auth/google/callback` | Exchanges the authorization code, verifies the Google account, and signs the user in. |
| `POST /session/parse-resume` | Extracts raw text from uploaded PDF, DOCX, or TXT resumes (`filename`, `resume_text`, `char_count`, `word_count`). |
| `POST /interview/start` | Authenticated interview entry point; associates a new interview with the signed-in account and returns `session_id`, `opening_text`, and `opening_audio_base64`. |
| `POST /session/start` | Backwards-compatible authenticated alias for starting an interview. |
| `POST /chat` | Accepts uploaded speech audio (`wav`, `webm`, `mp3`, etc.) + `session_id`, transcribes via Faster-Whisper, generates the next interviewer question, and returns `audio/wav` with metadata headers (`X-Transcript`, `X-Reply-Text`, `X-Turn`, `X-Max-Turns`, `X-Is-Complete`). |
| `POST /session/evaluate` | Evaluates the session transcript against the target role, job description, and resume, returning `score` and `feedback_markdown`. |

Interview and resume endpoints require a signed-in account. Frontend routes are `/#/sign-in`, `/#/sign-up`, and `/#/interview`.

---

## 📂 Project Structure

```text
ai-voice-interviewer/
├── app/
│   ├── api/            # FastAPI routes and dependency injection
│   ├── core/           # Validation, custom exceptions, sliding-window rate limiter
│   ├── models/         # Pydantic & dataclass schemas
│   ├── services/       # STT (faster-whisper), LLM (Gemini/Groq), TTS (Piper), memory, pipeline
│   ├── config.py       # Typed environment configuration
│   └── main.py         # FastAPI app entrypoint, CORS, exception handlers
├── client/             # Browser UI (HTML, CSS, Web Audio VAD client)
├── models/             # Downloaded Piper .onnx voice files (gitignored)
├── scripts/            # Voice downloader utility
├── tests/              # Offline pytest suite using service fakes
├── .env.example        # Environment variable template
├── pyproject.toml      # Tooling configuration (pytest, ruff, mypy)
└── requirements.txt    # Runtime Python dependencies
```

---

## 🧪 Running Tests

Install dev dependencies (`pytest`, `httpx`, `ruff`, `mypy`) and run the offline test suite (uses fake STT/LLM/TTS engines, so no API keys or model files are required):

```bash
pip install -r requirements-dev.txt
pytest
```
