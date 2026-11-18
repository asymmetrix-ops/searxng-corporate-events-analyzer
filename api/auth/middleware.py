from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse

from api.auth.tokens import extract_bearer_token, is_authenticated

PUBLIC_EXACT_PATHS = {
    "/login",
    "/api/auth/login",
    "/api/auth/logout",
}

PUBLIC_PREFIXES = (
    "/static",
)


def _is_public_path(path: str) -> bool:
    if path in PUBLIC_EXACT_PATHS:
        return True
    return any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)


def _wants_html(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept and "application/json" not in accept


class AuthMiddleware(BaseHTTPMiddleware):
    """Runs inside SessionMiddleware so request.session is populated."""

    async def dispatch(self, request: Request, call_next):
        if _is_public_path(request.url.path):
            return await call_next(request)

        if is_authenticated(request):
            return await call_next(request)

        if extract_bearer_token(request):
            return JSONResponse({"error": "Invalid or expired token"}, status_code=401)

        if request.url.path == "/" or _wants_html(request):
            return RedirectResponse("/login", status_code=302)

        return JSONResponse({"error": "Not authenticated"}, status_code=401)
