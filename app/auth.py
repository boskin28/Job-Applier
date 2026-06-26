"""Simple site-wide password protection.

A single hardcoded username/password gates the whole app via a signed session
cookie. No accounts, no database — just one credential pair. Override the
defaults with environment variables before hosting:

    JOBAPPLIER_USERNAME      (default "admin")
    JOBAPPLIER_PASSWORD      (default "jobapplier")
    JOBAPPLIER_SECRET        (cookie-signing key; defaults to one derived from
                              the password, so changing the password logs
                              everyone out)
    JOBAPPLIER_SECURE_COOKIE set to 1 when serving over HTTPS

Everything except the login page requires a valid session cookie; unauthenticated
page loads redirect to /login, unauthenticated API calls get a 401.
"""
from __future__ import annotations

import hashlib
import hmac
import os

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

USERNAME = os.environ.get("JOBAPPLIER_USERNAME", "admin")
PASSWORD = os.environ.get("JOBAPPLIER_PASSWORD", "jobapplier")
_SECRET = (os.environ.get("JOBAPPLIER_SECRET") or f"ja-session-v1::{PASSWORD}").encode()
_SECURE = os.environ.get("JOBAPPLIER_SECURE_COOKIE", "").lower() in ("1", "true", "yes")

COOKIE = "ja_session"
MAX_AGE = 7 * 24 * 3600  # 7 days
PUBLIC_PATHS = {"/login", "/logout", "/favicon.ico"}


def _token() -> str:
    return hmac.new(_SECRET, b"authenticated", hashlib.sha256).hexdigest()


def _is_authed(request: Request) -> bool:
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _token())


def _check_credentials(username: str, password: str) -> bool:
    # constant-time comparison on both fields
    return (hmac.compare_digest(username, USERNAME)
            & hmac.compare_digest(password, PASSWORD))


def setup_auth(app) -> None:
    @app.middleware("http")
    async def require_login(request: Request, call_next):
        if request.url.path in PUBLIC_PATHS or _is_authed(request):
            return await call_next(request)
        # Page navigations redirect to the login screen; API calls get a 401
        # (the SPA's fetch wrapper turns that into a redirect client-side).
        if request.method == "GET" and not request.url.path.startswith("/api"):
            return RedirectResponse("/login", status_code=303)
        return JSONResponse({"detail": "authentication required"}, status_code=401)

    @app.get("/login")
    def login_page():
        return HTMLResponse(_login_html())

    @app.post("/login")
    async def login_submit(request: Request):
        form = await request.form()
        username = str(form.get("username", ""))
        password = str(form.get("password", ""))
        if _check_credentials(username, password):
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, _token(), max_age=MAX_AGE, httponly=True,
                            samesite="lax", secure=_SECURE)
            return resp
        return HTMLResponse(_login_html(error=True), status_code=401)

    @app.get("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp


def _login_html(error: bool = False) -> str:
    err = ('<p class="err">Incorrect username or password.</p>' if error else "")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sign in · Job Applier</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Newsreader:ital,opsz,wght@0,6..72,400..700;1,6..72,400..600&family=Archivo:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: #f1f0ec; color: #181b1f; font-family: "Archivo", sans-serif; padding: 24px;
  }}
  .card {{
    background: #fff; border: 1px solid #e3e1da; border-radius: 14px;
    box-shadow: 0 1px 2px rgba(24,27,31,.05), 0 18px 48px -20px rgba(24,27,31,.25);
    width: 380px; max-width: 100%; padding: 34px 34px 30px;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; margin-bottom: 24px; }}
  .mark {{
    font-family: "Newsreader", serif; font-weight: 700; font-size: 15px;
    background: #a98a44; color: #181b1f; border-radius: 6px; padding: 2px 7px 3px; letter-spacing: .5px;
  }}
  .name {{ font-family: "Newsreader", serif; font-size: 21px; font-weight: 600; }}
  h1 {{ font-family: "Newsreader", serif; font-size: 27px; font-weight: 600; margin: 0 0 4px; }}
  .sub {{ color: #70747b; font-size: 14px; margin: 0 0 22px; }}
  label {{ display: block; font-size: 13px; font-weight: 600; color: #2c3036; margin-bottom: 14px; }}
  input {{
    display: block; width: 100%; margin-top: 5px; padding: 10px 12px; font: inherit; font-size: 14px;
    border: 1px solid #cfccc2; border-radius: 8px; background: #faf9f6; color: #181b1f;
  }}
  input:focus {{ outline: none; border-color: #114b5f; box-shadow: 0 0 0 3px #e7eff1; background: #fff; }}
  button {{
    width: 100%; margin-top: 6px; font: inherit; font-size: 15px; font-weight: 600;
    background: #114b5f; color: #fff; border: none; border-radius: 9px; padding: 12px; cursor: pointer;
  }}
  button:hover {{ background: #0d3a4a; }}
  .err {{
    background: #f6e7e4; border: 1px solid #e6c4bd; color: #a33c2e;
    font-size: 13px; padding: 9px 12px; border-radius: 8px; margin: 0 0 16px;
  }}
</style>
</head>
<body>
  <form class="card" method="post" action="/login">
    <div class="brand"><span class="mark">JA</span><span class="name">Job Applier</span></div>
    <h1>Sign in</h1>
    <p class="sub">This site is password-protected.</p>
    {err}
    <label>Username
      <input type="text" name="username" autocomplete="username" autofocus required>
    </label>
    <label>Password
      <input type="password" name="password" autocomplete="current-password" required>
    </label>
    <button type="submit">Sign in</button>
  </form>
</body>
</html>"""
