"""Login für den Remote-MCP-Server: OAuth 2.1 (über das MCP-SDK) mit genau einem Nutzer - Passwort + TOTP.

- Claude (App/claude.ai) registriert sich per Dynamic Client Registration, leitet dich auf /login,
  du gibst Passwort + 6-stelligen Code aus deiner Authenticator-App ein, Claude erhält Tokens.
- Redirects nur zu erlaubten Hosts (Standard: claude.ai, claude.com) - ein fremder Client kann sich so
  keine Tokens an eine eigene Adresse schicken lassen.
- Tokens werden nur als SHA-256-Hash gespeichert; Access 1 h, Refresh 30 Tage (rotierend).
- Nach 5 Fehlversuchen in 15 Minuten ist der Login 15 Minuten gesperrt; TOTP-Codes sind nur einmal gültig.
- /auth/forward: Forward-Auth für den Reverse Proxy (Web-Desktop) über ein signiertes Session-Cookie.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import threading
import time
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

SCOPE = "kleinanzeigen"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
CODE_TTL = 300
PENDING_TTL = 900
SESSION_TTL = 12 * 3600
PBKDF2_ITERATIONS = 600_000
MAX_FAILS = 5
FAIL_WINDOW = 15 * 60
COOKIE = "ka_session"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------- Passwort


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(dk, _unb64(digest))
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------- TOTP (RFC 6238)


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _hotp(secret_b32: str, counter: int, digits: int = 6) -> str:
    key = base64.b32decode(secret_b32.upper() + "=" * (-len(secret_b32) % 8))
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp_now(secret_b32: str, t: float | None = None, step: int = 30) -> str:
    return _hotp(secret_b32, int((time.time() if t is None else t) // step))


def totp_match(secret_b32: str, code: str, t: float | None = None, step: int = 30, window: int = 1) -> int | None:
    """Gibt den passenden Zeitzähler zurück (für Replay-Schutz) oder None."""
    code = "".join(ch for ch in code if ch.isdigit())
    if len(code) != 6:
        return None
    now = int((time.time() if t is None else t) // step)
    for counter in range(now - window, now + window + 1):
        if hmac.compare_digest(_hotp(secret_b32, counter), code):
            return counter
    return None


def otpauth_uri(secret_b32: str, account: str = "admin", issuer: str = "Kleinanzeigen-MCP") -> str:
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret_b32}"
            f"&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30")


# ---------------------------------------------------------------------------- Konfiguration


@dataclass
class AuthConfig:
    password_hash: str
    totp_secret: str
    session_secret: str

    @classmethod
    def load(cls, path: Path) -> AuthConfig:
        if not path.is_file():
            raise RuntimeError(f"Login nicht eingerichtet ({path} fehlt). Im Container ausführen: ka-setup auth")
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: data[k] for k in ("password_hash", "totp_secret", "session_secret")})

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=1), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        tmp.replace(path)


# ---------------------------------------------------------------------------- Provider


class SingleUserOAuthProvider:
    """Implementiert das OAuthAuthorizationServerProvider-Protokoll des MCP-SDK für genau einen Nutzer."""

    def __init__(self, config: AuthConfig, state_path: Path, public_url: str,
                 allowed_redirect_hosts: set[str], cookie_domain: str | None = None,
                 extra_next_hosts: set[str] | None = None):
        self.cfg = config
        self.state_path = state_path
        self.public_url = public_url.rstrip("/")
        self.allowed_redirect_hosts = {h.lower() for h in allowed_redirect_hosts}
        self.cookie_domain = cookie_domain or None
        self.next_hosts = {urlparse(self.public_url).hostname or ""} | {h.lower() for h in (extra_next_hosts or set())}
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, AuthorizationParams, float]] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._fails: list[float] = []
        self._last_totp_counter = -1
        self._state = self._load_state()

    # ------------------------------------------------------------ persistence

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except ValueError:
                pass
        return {"clients": {}, "access": {}, "refresh": {}}

    def _save_state(self) -> None:
        now = time.time()
        for kind in ("access", "refresh"):
            self._state[kind] = {k: v for k, v in self._state[kind].items() if (v.get("expires_at") or now + 1) > now}
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        tmp.replace(self.state_path)

    # ------------------------------------------------------------ helpers

    def _redirect_allowed(self, uri: str) -> bool:
        p = urlparse(uri)
        host = (p.hostname or "").lower()
        if host in {"localhost", "127.0.0.1"} and "localhost" in self.allowed_redirect_hosts:
            return p.scheme in ("http", "https")
        return p.scheme == "https" and host in self.allowed_redirect_hosts

    def _issue_tokens(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        with self._lock:
            self._state["access"][_sha(access)] = {"client_id": client_id, "scopes": scopes,
                                                   "expires_at": now + ACCESS_TTL, "resource": resource}
            self._state["refresh"][_sha(refresh)] = {"client_id": client_id, "scopes": scopes,
                                                     "expires_at": now + REFRESH_TTL, "resource": resource}
            self._save_state()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          scope=" ".join(scopes), refresh_token=refresh)

    # ------------------------------------------------------------ OAuthAuthorizationServerProvider

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self._state["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        bad = [str(u) for u in (client_info.redirect_uris or []) if not self._redirect_allowed(str(u))]
        if bad or not client_info.redirect_uris:
            raise RegistrationError(error="invalid_redirect_uri",
                                    error_description=f"Redirect-URI nicht erlaubt: {bad or 'keine'}")
        with self._lock:
            self._state["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            self._save_state()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self._redirect_allowed(str(params.redirect_uri)):
            raise AuthorizeError(error="invalid_request", error_description="Redirect-URI nicht erlaubt")
        req = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
            self._pending[req] = (client.client_id, params, now + PENDING_TTL)
        return f"{self.public_url}/login?req={req}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        code = self._codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        with self._lock:
            self._codes.pop(authorization_code.code, None)
        return self._issue_tokens(client.client_id, authorization_code.scopes or [SCOPE], authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        rec = self._state["refresh"].get(_sha(refresh_token))
        if not rec or rec["client_id"] != client.client_id or rec["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=rec["client_id"], scopes=rec["scopes"],
                            expires_at=rec["expires_at"], resource=rec.get("resource"), subject="admin")

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        with self._lock:
            self._state["refresh"].pop(_sha(refresh_token.token), None)
        return self._issue_tokens(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        rec = self._state["access"].get(_sha(token))
        if not rec or rec["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=rec["client_id"], scopes=rec["scopes"],
                           expires_at=rec["expires_at"], resource=rec.get("resource"), subject="admin")

    async def revoke_token(self, token) -> None:
        with self._lock:
            for kind in ("access", "refresh"):
                self._state[kind].pop(_sha(token.token), None)
            self._save_state()

    # ------------------------------------------------------------ login + session

    def _locked_out(self) -> bool:
        now = time.time()
        self._fails = [t for t in self._fails if now - t < FAIL_WINDOW]
        return len(self._fails) >= MAX_FAILS

    def check_credentials(self, password: str, code: str) -> bool:
        with self._lock:
            if self._locked_out():
                return False
            ok_pw = verify_password(password, self.cfg.password_hash)
            counter = totp_match(self.cfg.totp_secret, code)
            if ok_pw and counter is not None and counter > self._last_totp_counter:
                self._last_totp_counter = counter
                self._fails.clear()
                return True
            self._fails.append(time.time())
            return False

    def make_session(self) -> str:
        payload = _b64(json.dumps({"exp": int(time.time()) + SESSION_TTL, "n": secrets.token_hex(4)}).encode())
        sig = _b64(hmac.new(self.cfg.session_secret.encode(), payload.encode(), hashlib.sha256).digest())
        return f"{payload}.{sig}"

    def session_valid(self, value: str | None) -> bool:
        if not value or "." not in value:
            return False
        payload, sig = value.rsplit(".", 1)
        expected = _b64(hmac.new(self.cfg.session_secret.encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return False
        try:
            return json.loads(_unb64(payload))["exp"] > time.time()
        except (ValueError, KeyError):
            return False

    def _safe_next(self, url: str | None) -> str | None:
        if not url:
            return None
        p = urlparse(url)
        return url if p.scheme == "https" and (p.hostname or "").lower() in self.next_hosts else None

    def _set_cookie(self, resp: Response) -> Response:
        resp.set_cookie(COOKIE, self.make_session(), max_age=SESSION_TTL, httponly=True, secure=True,
                        samesite="lax", domain=self.cookie_domain)
        return resp

    # ------------------------------------------------------------ routes

    async def login_page(self, request: Request) -> Response:
        if request.method == "POST":
            form = await request.form()
            req, nxt = str(form.get("req") or ""), str(form.get("next") or "")
            if self._locked_out():
                return _page("Zu viele Fehlversuche - bitte 15 Minuten warten.", req, nxt, status=429)
            if not self.check_credentials(str(form.get("password") or ""), str(form.get("code") or "")):
                return _page("Passwort oder Code falsch.", req, nxt, status=401)
            if req:
                with self._lock:
                    pending = self._pending.pop(req, None)
                if not pending or pending[2] < time.time():
                    return _page("Anmeldeanfrage abgelaufen - in Claude erneut verbinden.", "", "", status=400)
                client_id, params, _ = pending
                code = AuthorizationCode(
                    code=secrets.token_urlsafe(32), scopes=params.scopes or [SCOPE],
                    expires_at=time.time() + CODE_TTL, client_id=client_id, code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    resource=params.resource or f"{self.public_url}/mcp", subject="admin")
                with self._lock:
                    self._codes[code.code] = code
                target = construct_redirect_uri(str(params.redirect_uri), code=code.code, state=params.state)
                return self._set_cookie(RedirectResponse(target, status_code=302))
            if self._safe_next(nxt):
                return self._set_cookie(RedirectResponse(nxt, status_code=302))
            return self._set_cookie(HTMLResponse(_SHELL.format(body="<p>Angemeldet.</p>")))
        req = request.query_params.get("req", "")
        nxt = request.query_params.get("next", "")
        return _page("", req, nxt)

    async def forward_auth(self, request: Request) -> Response:
        if self.session_valid(request.cookies.get(COOKIE)):
            return PlainTextResponse("ok")
        if request.query_params.get("redirect") == "1":
            host = request.headers.get("x-forwarded-host", "")
            uri = request.headers.get("x-forwarded-uri", "/")
            nxt = f"https://{host}{uri}" if host else ""
            return RedirectResponse(f"{self.public_url}/login?next={quote(nxt, safe='')}", status_code=302)
        return PlainTextResponse("unauthorized", status_code=401)

    async def logout(self, request: Request) -> Response:
        resp = HTMLResponse(_SHELL.format(body="<p>Abgemeldet.</p>"))
        resp.delete_cookie(COOKIE, domain=self.cookie_domain)
        return resp


_SHELL = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Kleinanzeigen-MCP</title>
<style>body{{font-family:system-ui,sans-serif;max-width:26rem;margin:3rem auto;padding:0 1rem}}
input,button{{font-size:1.1rem;width:100%;padding:.6rem;margin:.3rem 0 1rem;box-sizing:border-box}}
.err{{color:#b00020}}</style></head><body><h2>Kleinanzeigen-MCP</h2>{body}</body></html>"""


def _page(error: str, req: str, nxt: str, status: int = 200) -> HTMLResponse:
    body = (f'<p class="err">{escape(error)}</p>' if error else "") + f"""
<form method="post" action="login" autocomplete="off">
<input type="hidden" name="req" value="{escape(req)}"><input type="hidden" name="next" value="{escape(nxt)}">
<label>Passwort<input type="password" name="password" autocomplete="current-password" required autofocus></label>
<label>Code aus der Authenticator-App<input name="code" inputmode="numeric" pattern="[0-9 ]*" maxlength="7"
 autocomplete="one-time-code" required></label>
<button type="submit">Anmelden</button></form>"""
    return HTMLResponse(_SHELL.format(body=body), status_code=status,
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})
