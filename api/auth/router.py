import os

import requests
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .constants import SESSION_EMAIL_KEY, SESSION_TOKEN_KEY
from .schemas import AuthStatusResponse, LoginRequest
from .tokens import extract_bearer_token, get_request_auth_token, validate_xano_bearer_token

router = APIRouter()

XANO_BASE_URL = os.getenv("XANO_BASE_URL", "https://xdil-abvj-o7rq.e2.xano.io").rstrip("/")
XANO_AUTH_LOGIN_PATH = "/api:vnXelut6/auth/login"


XANO_SERVICE_LOGIN_PATH = "/api:vnXelut6/auth/service-login"


def _login_path_for(email: str) -> str:
    # Service accounts (comma separated in SERVICE_LOGIN_EMAILS) sign in through the dedicated service endpoint;
    # people keep using the regular login (with device verification).
    allowed = {e.strip().lower() for e in os.getenv("SERVICE_LOGIN_EMAILS", "").split(",") if e.strip()}
    # The search engine's own service account (XANO_EMAIL) is always a service account.
    xano_email = os.getenv("XANO_EMAIL", "").strip().lower()
    if xano_email:
        allowed.add(xano_email)
    return XANO_SERVICE_LOGIN_PATH if (email or "").strip().lower() in allowed else XANO_AUTH_LOGIN_PATH


def _xano_user_login(email: str, password: str) -> dict:
    try:
        resp = requests.post(
            f"{XANO_BASE_URL}{_login_path_for(email)}",
            json={"email": email, "password": password},
            timeout=10,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Auth service unavailable: {exc}") from exc

    if resp.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    try:
        resp.raise_for_status()
    except requests.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Auth service error") from exc

    data = resp.json()
    token = (data.get("authToken") or "").strip()
    if not token:
        raise HTTPException(status_code=502, detail="Auth service returned no token")
    return data


@router.post("/login", response_model=AuthStatusResponse)
async def login(body: LoginRequest, request: Request) -> AuthStatusResponse:
    data = _xano_user_login(body.email, body.password)
    request.session[SESSION_TOKEN_KEY] = data.get("authToken", "")
    request.session[SESSION_EMAIL_KEY] = body.email.strip().lower()
    return AuthStatusResponse(authenticated=True, email=request.session[SESSION_EMAIL_KEY])


@router.post("/logout")
async def logout(request: Request) -> JSONResponse:
    request.session.clear()
    return JSONResponse({"ok": True})


@router.get("/me", response_model=AuthStatusResponse)
async def me(request: Request) -> AuthStatusResponse:
    token = get_request_auth_token(request)
    email = request.session.get(SESSION_EMAIL_KEY, "")
    if token and not email and extract_bearer_token(request):
        return AuthStatusResponse(authenticated=validate_xano_bearer_token(token), email="")
    return AuthStatusResponse(authenticated=bool(token), email=email or "")
