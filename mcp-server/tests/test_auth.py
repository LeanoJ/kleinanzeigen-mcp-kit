"""OAuth-Login (Passwort + TOTP), Forward-Auth und Upload über die echte HTTP-App des Servers."""

import base64
import hashlib
import importlib.util
import io
import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.shared import _otel
from PIL import Image
from starlette.testclient import TestClient

from auth import AuthConfig, hash_password, new_totp_secret, totp_match, totp_now, verify_password
from conftest import FAKE_BOT

PUBLIC = "https://ka.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "richtig-gutes-Passwort-42"


# ---------------------------------------------------------------------------- Grundbausteine


def test_totp_rfc6238_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp_now(secret, t=59) == "287082"
    assert totp_now(secret, t=1111111109) == "081804"
    assert totp_now(secret, t=1234567890) == "005924"
    assert totp_match(secret, "287 082", t=59) is not None
    assert totp_match(secret, "287082", t=59 + 90) is None  # außerhalb des Fensters


def test_password_hash():
    h = hash_password(PASSWORD, iterations=1000)
    assert verify_password(PASSWORD, h) and not verify_password("falsch", h)
    assert not verify_password(PASSWORD, "kaputt")


# ---------------------------------------------------------------------------- HTTP-App


@pytest.fixture
def remote(project: Path, tmp_path: Path, monkeypatch, record_file):
    secret = new_totp_secret()
    state = tmp_path / "state"
    AuthConfig(hash_password(PASSWORD, iterations=1000), secret, "s" * 32).save(state / "auth.json")
    creds = tmp_path / "credentials.env"
    creds.write_text("KLEINANZEIGEN_BOT_USERNAME=tester@example.org\nKLEINANZEIGEN_BOT_PASSWORD=pw\n", encoding="utf-8")
    creds.chmod(0o600)
    for k, v in {
        "KA_TRANSPORT": "http", "KA_ROOT": str(project), "KA_PUBLIC_URL": PUBLIC, "KA_DESKTOP_URL": "https://desk.test",
        "KA_STATE_DIR": str(state), "KA_ALLOWED_REDIRECT_HOSTS": "claude.ai,claude.com",
        "KA_BOT_CMD": json.dumps([sys.executable, str(FAKE_BOT)]), "KA_CONSOLE_MODE": "0", "KA_INTERACTIVE": "0",
        "KA_CREDENTIALS_FILE": str(creds), "KA_COOKIE_DOMAIN": "",
    }.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(f"server_remote_{time.time_ns()}", Path(__file__).parent.parent / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    app = mod._server.streamable_http_app(transport_security=mod.http_security(8080))
    with TestClient(app, base_url=PUBLIC, follow_redirects=False) as client:
        yield client, mod, secret


def _pkce():
    verifier = base64.urlsafe_b64encode(b"v" * 40).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _register(client, redirect=CALLBACK):
    return client.post("/register", json={"redirect_uris": [redirect], "client_name": "Claude",
                                          "grant_types": ["authorization_code", "refresh_token"],
                                          "response_types": ["code"], "token_endpoint_auth_method": "client_secret_post"})


def _authorize(client, reg, challenge, state="xyz"):
    return client.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CALLBACK, "state": state,
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "kleinanzeigen",
        "resource": f"{PUBLIC}/mcp"})


def _login(client, login_url, code, password=PASSWORD):
    req = parse_qs(urlparse(login_url).query)["req"][0]
    return client.post("/login", data={"req": req, "password": password, "code": code})


def _full_login(client, secret):
    reg = _register(client).json()
    verifier, challenge = _pkce()
    login_url = _authorize(client, reg, challenge).headers["location"]
    resp = _login(client, login_url, totp_now(secret))
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                      "client_id": reg["client_id"], "client_secret": reg.get("client_secret", ""),
                                      "code_verifier": verifier})
    return reg, tok


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


def test_full_oauth_flow_and_mcp_access(remote):
    client, _, secret = remote
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"].rstrip("/") == PUBLIC and "registration_endpoint" in meta

    assert client.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 401

    reg = _register(client).json()
    verifier, challenge = _pkce()
    resp = _authorize(client, reg, challenge)
    assert resp.status_code == 302 and resp.headers["location"].startswith(f"{PUBLIC}/login?req=")
    login_url = resp.headers["location"]
    assert client.get(login_url.replace(PUBLIC, "")).status_code == 200

    bad = _login(client, login_url, "000000")
    assert bad.status_code == 401 and "location" not in bad.headers

    ok = _login(client, login_url, totp_now(secret))
    assert ok.status_code == 302
    target = urlparse(ok.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == CALLBACK
    params = parse_qs(target.query)
    assert params["state"] == ["xyz"]

    tok = client.post("/token", data={"grant_type": "authorization_code", "code": params["code"][0],
                                      "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                      "client_secret": reg.get("client_secret", ""), "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    tokens = tok.json()
    auth = {**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"}
    assert client.post("/mcp", json=INIT, headers=auth).status_code == 200

    # Code ist nur einmal gültig
    again = client.post("/token", data={"grant_type": "authorization_code", "code": params["code"][0],
                                        "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                        "client_secret": reg.get("client_secret", ""), "code_verifier": verifier})
    assert again.status_code == 400

    # Refresh rotiert: altes Refresh-Token danach ungültig
    ref = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": reg["client_id"],
           "client_secret": reg.get("client_secret", "")}
    assert client.post("/token", data=ref).status_code == 200
    assert client.post("/token", data=ref).status_code == 400


def test_message_content_stays_out_of_telemetry_and_logs(remote, monkeypatch, caplog):
    client, _, secret = remote
    _, tok = _full_login(client, secret)
    auth = {**MCP_HEADERS, "Authorization": f"Bearer {tok.json()['access_token']}"}
    init = client.post("/mcp", json=INIT, headers=auth)
    auth["mcp-session-id"] = init.headers["mcp-session-id"]
    auth["mcp-protocol-version"] = INIT["params"]["protocolVersion"]
    client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=auth)
    tracer = MagicMock()
    monkeypatch.setattr(_otel, "_tracer", tracer)
    caplog.set_level("INFO")
    text = "PrivateTestnachricht testkontakt@example.invalid"

    def call(rid, name, **args):
        response = client.post("/mcp", headers=auth, json={
            "jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": name, "arguments": args}})
        assert response.status_code == 200
        data = next(line for line in response.text.splitlines() if line.startswith("data:"))
        return json.loads(data.removeprefix("data:"))["result"]

    saved = call(2, "save_message_draft", text=text, kind="new")["structuredContent"]
    preview = call(3, "get_message_draft", draft_id=saved["draft_id"])
    assert preview["structuredContent"]["text"] == text
    assert call(4, "save_message_draft", text=text, kind="reply", conversation_id=text)["isError"]
    assert call(5, "save_message_draft", text=text, kind=text)["isError"]
    observed = str(tracer.mock_calls) + caplog.text
    assert "save_message_draft" in str(tracer.mock_calls) and "get_message_draft" in str(tracer.mock_calls)
    assert "PrivateTestnachricht" not in observed and "testkontakt@example.invalid" not in observed


def test_foreign_redirect_rejected(remote):
    client, _, _ = remote
    assert _register(client, "https://evil.example/cb").status_code == 400


def test_wrong_pkce_verifier_rejected(remote):
    client, _, secret = remote
    reg = _register(client).json()
    _, challenge = _pkce()
    resp = _login(client, _authorize(client, reg, challenge).headers["location"], totp_now(secret))
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                      "client_id": reg["client_id"], "client_secret": reg.get("client_secret", ""),
                                      "code_verifier": "falscher-verifier-" + "x" * 30})
    assert tok.status_code == 400


def test_totp_replay_and_lockout(remote):
    client, mod, secret = remote
    reg = _register(client).json()
    _, challenge = _pkce()
    code = totp_now(secret)
    first = _login(client, _authorize(client, reg, challenge).headers["location"], code)
    assert first.status_code == 302
    replay = _login(client, _authorize(client, reg, challenge).headers["location"], code)
    assert replay.status_code == 401, "derselbe TOTP-Code darf nicht zweimal funktionieren"
    for _ in range(5):
        _login(client, _authorize(client, reg, challenge).headers["location"], "123456", password="falsch")
    locked = _login(client, _authorize(client, reg, challenge).headers["location"], totp_now(secret, t=time.time() + 30))
    assert locked.status_code == 429


def test_forward_auth_for_desktop(remote):
    client, _, secret = remote
    assert client.get("/auth/forward").status_code == 401
    redir = client.get("/auth/forward?redirect=1", headers={"X-Forwarded-Host": "desk.test", "X-Forwarded-Uri": "/vnc"})
    assert redir.status_code == 302 and "next=https%3A%2F%2Fdesk.test%2Fvnc" in redir.headers["location"]
    # Login über next (Desktop) setzt das Session-Cookie und leitet nur zu erlaubten Hosts weiter
    resp = client.post("/login", data={"req": "", "next": "https://desk.test/vnc", "password": PASSWORD,
                                       "code": totp_now(secret)})
    assert resp.status_code == 302 and resp.headers["location"] == "https://desk.test/vnc"
    assert client.get("/auth/forward").status_code == 200
    evil = client.post("/login", data={"req": "", "next": "https://evil.example/", "password": PASSWORD,
                                       "code": totp_now(secret, t=time.time() + 30)})
    assert evil.status_code == 200 and "location" not in evil.headers


def test_upload_link_and_page(remote, project):
    client, mod, _ = remote
    link = mod.uploads.make_link("Fotos vom Router")
    path = link["url"].replace(PUBLIC, "")
    assert client.get(path).status_code == 200
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), (1, 2, 3)).save(buf, "JPEG")
    resp = client.post(path, files=[("files", ("IMG_1.jpg", buf.getvalue(), "image/jpeg")),
                                    ("files", ("notiz.txt", b"kein bild", "text/plain"))])
    assert resp.status_code == 200 and "1 Foto(s) hochgeladen" in resp.text
    saved = list((project / "eingang").rglob("*.jpg"))
    assert len(saved) == 1 and saved[0].parent.name.startswith("upload-")
    tampered = path[:-3] + ("AAA" if not path.endswith("AAA") else "BBB")
    assert client.get(tampered).status_code == 403


def test_remote_take_photos_only_from_inbox(remote, tmp_path):
    _, mod, _ = remote
    outside = tmp_path / "geheim.jpg"
    Image.new("RGB", (10, 10)).save(outside, "JPEG")
    with pytest.raises(Exception, match="nur Fotos aus dem Eingang"):
        mod.take_photos("neu-foto", [str(outside)])


def test_host_check_accepts_public_url_with_port(remote):
    """Tailscale Funnel auf :8443/:10000: der Host-Header enthält den Port und muss erlaubt sein."""
    _, mod, _ = remote
    assert all(":10000" not in h for h in mod.http_security(8080).allowed_hosts)
    mod.PUBLIC_URL = "https://box.tail1234.ts.net:10000"
    sec = mod.http_security(8080)
    assert "box.tail1234.ts.net:10000" in sec.allowed_hosts and "box.tail1234.ts.net" in sec.allowed_hosts
    assert "https://box.tail1234.ts.net:10000" in sec.allowed_origins
