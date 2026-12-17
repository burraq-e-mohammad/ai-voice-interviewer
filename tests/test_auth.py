"""Authentication and user-owned interview API tests."""

from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app.api.auth_routes import GOOGLE_STATE_COOKIE_NAME, _fetch_google_identity
from app.api.dependencies import get_app_settings
from app.config import Settings
from app.main import app
from app.services.auth import AuthService
from tests.conftest import FAKE_AUDIO


def test_registration_creates_persistent_authenticated_session(client: TestClient) -> None:
    response = client.get("/auth/me")

    assert response.status_code == 200
    assert response.json() == {
        "id": 1,
        "name": "Test Candidate",
        "email": "candidate@example.com",
    }


def test_duplicate_registration_and_invalid_password_are_rejected(
    client: TestClient,
) -> None:
    duplicate = client.post(
        "/auth/register",
        json={
            "name": "Another Candidate",
            "email": "CANDIDATE@example.com",
            "password": "a-different-strong-password",
        },
    )
    assert duplicate.status_code == 409

    client.cookies.clear()
    invalid_login = client.post(
        "/auth/login",
        json={"email": "candidate@example.com", "password": "incorrect-password"},
    )
    assert invalid_login.status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_login_and_logout_manage_http_only_session_cookie(client: TestClient) -> None:
    client.cookies.clear()
    login = client.post(
        "/auth/login",
        json={"email": "candidate@example.com", "password": "a-strong-test-password"},
    )

    assert login.status_code == 200
    assert "httponly" in login.headers["set-cookie"].lower()
    assert client.get("/auth/me").status_code == 200

    logout = client.post("/auth/logout")
    assert logout.status_code == 204
    assert client.get("/auth/me").status_code == 401


def test_interview_start_requires_auth_and_sessions_belong_to_creator(
    client: TestClient,
) -> None:
    client.cookies.clear()
    profile = {"profile": {"name": "Alex", "position": "Engineer", "company": "Stripe"}}
    assert client.post("/interview/start", json=profile).status_code == 401
    unauthenticated_chat = client.post(
        "/chat",
        files={"audio": ("voice.wav", FAKE_AUDIO, "audio/wav")},
        data={"session_id": "unauthenticated-session"},
    )
    assert unauthenticated_chat.status_code == 401

    first_login = client.post(
        "/auth/login",
        json={"email": "candidate@example.com", "password": "a-strong-test-password"},
    )
    assert first_login.status_code == 200
    started = client.post("/interview/start", json=profile)
    assert started.status_code == 200
    session_id = started.json()["session_id"]

    client.post(
        "/auth/logout",
    )
    second_account = client.post(
        "/auth/register",
        json={
            "name": "Second Candidate",
            "email": "second@example.com",
            "password": "another-strong-password",
        },
    )
    assert second_account.status_code == 201

    response = client.post(
        "/chat",
        files={"audio": ("voice.wav", FAKE_AUDIO, "audio/wav")},
        data={"session_id": session_id},
    )
    assert response.status_code == 404


def test_accounts_and_sessions_survive_database_reopen(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("app.services.auth.PASSWORD_ITERATIONS", 10_000)
    database_path = tmp_path / "auth.sqlite3"
    auth_service = AuthService(database_path=database_path, session_ttl_seconds=3600)
    user, token = auth_service.register(
        "Persistent Candidate",
        "persistent@example.com",
        "a-long-persistent-password",
    )
    reopened_service = AuthService(database_path=database_path, session_ttl_seconds=3600)

    assert reopened_service.get_user_for_session(token) == user
    logged_in, _new_token = reopened_service.login(
        "persistent@example.com", "a-long-persistent-password"
    )
    assert logged_in == user


def test_google_oauth_start_redirects_with_state_when_configured(client: TestClient) -> None:
    settings = Settings(
        _env_file=None,
        google_oauth_client_id="test-client-id",
        google_oauth_client_secret="test-client-secret",
        google_oauth_redirect_uri="http://localhost:8000/auth/google/callback",
    )
    app.dependency_overrides[get_app_settings] = lambda: settings

    response = client.get("/auth/google/start", follow_redirects=False)

    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    query = parse_qs(location.query)
    assert location.netloc == "accounts.google.com"
    assert query["client_id"] == ["test-client-id"]
    assert query["redirect_uri"] == ["http://localhost:8000/auth/google/callback"]
    assert query["state"]
    assert response.cookies.get(GOOGLE_STATE_COOKIE_NAME) == query["state"][0]
    assert "httponly" in response.headers["set-cookie"].lower()


def test_google_callback_links_verified_identity_and_sets_session(
    client: TestClient,
    monkeypatch,
) -> None:
    settings = Settings(
        _env_file=None,
        google_oauth_client_id="test-client-id",
        google_oauth_client_secret="test-client-secret",
    )
    app.dependency_overrides[get_app_settings] = lambda: settings
    monkeypatch.setattr(
        "app.api.auth_routes._fetch_google_identity",
        lambda _code, _settings: (
            "Google Candidate",
            "candidate@example.com",
            "google-subject-123",
        ),
    )
    state = "test-oauth-state"
    client.cookies.set(GOOGLE_STATE_COOKIE_NAME, state, path="/auth/google")

    response = client.get(
        "/auth/google/callback",
        params={"code": "test-auth-code", "state": state},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "http://localhost:5500/#/interview"
    assert client.get("/auth/me").json()["email"] == "candidate@example.com"

    second_state = "second-test-oauth-state"
    client.cookies.set(GOOGLE_STATE_COOKIE_NAME, second_state, path="/auth/google")
    monkeypatch.setattr(
        "app.api.auth_routes._fetch_google_identity",
        lambda _code, _settings: (
            "New Google Candidate",
            "google.candidate@example.com",
            "google-subject-456",
        ),
    )
    second_response = client.get(
        "/auth/google/callback",
        params={"code": "another-test-code", "state": second_state},
        follow_redirects=False,
    )
    assert second_response.status_code == 303
    assert client.get("/auth/me").json()["email"] == "google.candidate@example.com"


def test_google_sign_in_has_clear_unconfigured_redirect(client: TestClient) -> None:
    app.dependency_overrides[get_app_settings] = lambda: Settings(
        _env_file=None,
        google_oauth_client_id="",
        google_oauth_client_secret="",
    )

    response = client.get("/auth/google/start", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"].endswith(
        "/#/sign-in?google_error=not_configured"
    )


def test_google_callback_rejects_missing_state_cookie(client: TestClient) -> None:
    response = client.get(
        "/auth/google/callback",
        params={"code": "test-auth-code", "state": "forged-state"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].endswith("/#/sign-in?google_error=state")


def test_google_identity_exchange_uses_verified_userinfo(monkeypatch) -> None:
    settings = Settings(
        _env_file=None,
        google_oauth_client_id="test-client-id",
        google_oauth_client_secret="test-client-secret",
        google_oauth_redirect_uri="http://localhost:8000/auth/google/callback",
    )
    payloads = iter(
        [
            b'{"access_token":"short-lived-token"}',
            b'{"sub":"google-subject","email":"person@example.com","email_verified":true,"name":"Person"}',
        ]
    )
    requests = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc_value, _traceback):
            return None

        def read(self):
            return next(payloads)

    def fake_urlopen(request, timeout):
        requests.append((request, timeout))
        return FakeResponse()

    monkeypatch.setattr("app.api.auth_routes.urlopen", fake_urlopen)

    identity = _fetch_google_identity("authorization-code", settings)

    assert identity == ("Person", "person@example.com", "google-subject")
    assert len(requests) == 2
    assert requests[0][1] == 10
    assert requests[1][0].get_header("Authorization") == "Bearer short-lived-token"
