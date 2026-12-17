"""Account registration and browser-session endpoints."""

import json
import logging
import secrets
from typing import Annotated
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from app.api.dependencies import (
    enforce_rate_limit,
    get_app_settings,
    get_auth_service,
    get_current_user,
)
from app.config import Settings
from app.models.schemas import (
    AuthenticatedUserResponse,
    AuthSessionResponse,
    LoginRequest,
    RegisterRequest,
)
from app.services.auth import AUTH_COOKIE_NAME, AuthenticatedUser, AuthService

logger = logging.getLogger(__name__)
auth_router = APIRouter(prefix="/auth", tags=["authentication"])
GOOGLE_STATE_COOKIE_NAME = "burraq_google_oauth_state"
GOOGLE_STATE_TTL_SECONDS = 600
GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=settings.auth_session_ttl_seconds,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/",
    )


def _public_user(user: AuthenticatedUser) -> AuthenticatedUserResponse:
    return AuthenticatedUserResponse(id=user.id, name=user.name, email=user.email)


def _google_error_redirect(reason: str, settings: Settings) -> RedirectResponse:
    response = RedirectResponse(
        url=f"{settings.frontend_url.rstrip('/')}/#/sign-in?google_error={reason}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    response.delete_cookie(
        key=GOOGLE_STATE_COOKIE_NAME,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
        path="/auth/google",
    )
    return response


def _fetch_google_identity(code: str, settings: Settings) -> tuple[str, str, str]:
    token_request = UrlRequest(
        GOOGLE_TOKEN_URL,
        data=urlencode(
            {
                "code": code,
                "client_id": settings.google_oauth_client_id,
                "client_secret": settings.google_oauth_client_secret.get_secret_value(),
                "redirect_uri": settings.google_oauth_redirect_uri,
                "grant_type": "authorization_code",
            }
        ).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen(token_request, timeout=10) as token_response:
        token_data = json.loads(token_response.read())
    access_token = token_data.get("access_token") if isinstance(token_data, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("Google did not return an access token.")

    profile_request = UrlRequest(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urlopen(profile_request, timeout=10) as profile_response:
        profile = json.loads(profile_response.read())
    if not isinstance(profile, dict) or profile.get("email_verified") is not True:
        raise ValueError("Google account email is not verified.")

    subject = profile.get("sub")
    email = profile.get("email")
    name = profile.get("name")
    if not all(isinstance(value, str) and value for value in (subject, email)):
        raise ValueError("Google returned an incomplete account profile.")
    if not isinstance(name, str) or not name.strip():
        name = email.split("@", 1)[0]
    return name.strip(), email.strip().lower(), subject


@auth_router.post(
    "/register",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(enforce_rate_limit)],
)
async def register(
    request: RegisterRequest,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> AuthSessionResponse:
    result = await run_in_threadpool(
        auth_service.register, request.name, request.email, request.password
    )
    if result is None:
        raise HTTPException(status_code=409, detail="An account with that email already exists.")

    user, token = result
    _set_session_cookie(response, token, settings)
    return AuthSessionResponse(user=_public_user(user))


@auth_router.post(
    "/login",
    response_model=AuthSessionResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def login(
    request: LoginRequest,
    response: Response,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> AuthSessionResponse:
    result = await run_in_threadpool(auth_service.login, request.email, request.password)
    if result is None:
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")

    user, token = result
    _set_session_cookie(response, token, settings)
    return AuthSessionResponse(user=_public_user(user))


@auth_router.get("/me", response_model=AuthenticatedUserResponse)
async def current_user(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUserResponse:
    return _public_user(user)


@auth_router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Response:
    token = request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        await run_in_threadpool(auth_service.revoke_session, token)
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/",
    )
    return response


@auth_router.get("/google/start", dependencies=[Depends(enforce_rate_limit)])
async def start_google_login(
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> RedirectResponse:
    if (
        not settings.google_oauth_client_id.strip()
        or not settings.google_oauth_client_secret.get_secret_value()
    ):
        return _google_error_redirect("not_configured", settings)

    state = secrets.token_urlsafe(32)
    query = urlencode(
        {
            "client_id": settings.google_oauth_client_id,
            "redirect_uri": settings.google_oauth_redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
        }
    )
    authorize_url = f"{GOOGLE_AUTHORIZE_URL}?{query}"
    response = RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)
    response.set_cookie(
        key=GOOGLE_STATE_COOKIE_NAME,
        value=state,
        max_age=GOOGLE_STATE_TTL_SECONDS,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
        path="/auth/google",
    )
    return response


@auth_router.get("/google/callback")
async def google_callback(
    request: Request,
    settings: Annotated[Settings, Depends(get_app_settings)],
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    state_cookie = request.cookies.get(GOOGLE_STATE_COOKIE_NAME)
    if (
        not state
        or not state_cookie
        or not secrets.compare_digest(state, state_cookie)
    ):
        return _google_error_redirect("state", settings)
    if error or not code:
        return _google_error_redirect("provider", settings)

    try:
        name, email, google_subject = await run_in_threadpool(
            _fetch_google_identity, code, settings
        )
        result = await run_in_threadpool(
            auth_service.login_with_google, name, email, google_subject
        )
    except (OSError, URLError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Google sign-in could not be completed (%s).", type(exc).__name__)
        return _google_error_redirect("provider", settings)

    if result is None:
        return _google_error_redirect("account", settings)

    _, token = result
    response = RedirectResponse(
        url=f"{settings.frontend_url.rstrip('/')}/#/interview",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    _set_session_cookie(response, token, settings)
    response.delete_cookie(
        key=GOOGLE_STATE_COOKIE_NAME,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite="lax",
        path="/auth/google",
    )
    return response
