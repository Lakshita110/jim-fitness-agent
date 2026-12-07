"""Email + password signup/login/logout — sets the signed session cookie
(auth.py) that every other route group's _require_user reads."""

from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

from jim import auth
from jim.web import deps

router = APIRouter()

_SIGNUP_PAGE = Path(__file__).with_name("signup.html")


def _skill_file() -> Path | None:
    """skills/jim-coach/SKILL.md from the repo root: next to the source tree
    locally, or the working directory on Vercel (vercel.json includeFiles)."""
    for root in (Path.cwd(), *Path(__file__).resolve().parents):
        f = root / "skills" / "jim-coach" / "SKILL.md"
        if f.is_file():
            return f
    return None


@router.get("/skill/jim-coach.md", include_in_schema=False)
def skill_download() -> FileResponse:
    f = _skill_file()
    if f is None:
        raise HTTPException(status_code=404, detail="skill file not bundled with this deploy")
    return FileResponse(f, media_type="text/markdown", filename="SKILL.md")


@router.get("/signup", include_in_schema=False)
@router.get("/", include_in_schema=False)
def signup_page() -> FileResponse:
    """The one HTML page: a self-contained signup -> connect Garmin -> copy
    connector URL flow over the JSON routes below, so a new athlete doesn't
    need curl. Everything else stays JSON-only."""
    return FileResponse(_SIGNUP_PAGE, media_type="text/html")


class SignupBody(BaseModel):
    email: str
    password: str


class LoginBody(BaseModel):
    email: str
    password: str


def _set_session_cookie(response: Response, user_id: int, secure: bool) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE_NAME,
        auth.create_session_token(user_id),
        max_age=auth.SESSION_MAX_AGE,
        httponly=True,   # JS can't read it, so an XSS can't exfiltrate the session
        secure=secure,   # https only in prod; must be off on plain-http localhost
        samesite="lax",
    )


@router.post("/auth/signup")
def auth_signup(body: SignupBody, request: Request, response: Response) -> dict:
    deps._ready()
    try:
        user = auth.create_user(body.email, body.password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    _set_session_cookie(response, user.id, secure=request.url.scheme == "https")
    # Same token as the cookie, also returned as a plain string — a browser
    # never needs this (it already has the cookie), but a non-browser client
    # (the MCP server, a script) has nowhere else to get it. Paste it once
    # into that client's own config; it's the only place it needs to live.
    return {"ok": True, "token": auth.create_session_token(user.id)}


@router.post("/auth/login")
def auth_login(body: LoginBody, request: Request, response: Response) -> dict:
    deps._ready()
    user = auth.authenticate(body.email, body.password)
    if user is None:
        # Generic on purpose: same message whether the email doesn't exist or
        # the password is wrong, so the response can't be used to enumerate
        # accounts.
        raise HTTPException(status_code=401, detail="invalid email or password")
    _set_session_cookie(response, user.id, secure=request.url.scheme == "https")
    return {"ok": True, "token": auth.create_session_token(user.id)}


@router.post("/auth/logout")
def auth_logout(response: Response) -> dict:
    response.delete_cookie(auth.SESSION_COOKIE_NAME)
    return {"ok": True}
