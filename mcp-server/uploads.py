"""Foto-Upload per Link: Claude erzeugt einen zeitlich begrenzten Link, du wählst am Handy Fotos aus.

Der Link ist HMAC-signiert (kein Login nötig, aber nicht erratbar) und 30 Minuten gültig.
Die Fotos landen unverändert in eingang/upload-<zeit>-<batch>/; Übernahme in eine Anzeige per take_photos.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime
from html import escape
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

import photos
from ads import AdError

MAX_FILES = 30
MAX_FILE_BYTES = 25 * 1024 * 1024


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Uploads:
    def __init__(self, root: Path, secret: str, public_url: str | None, ttl_s: int = 1800):
        self.root = root
        self.secret = secret.encode()
        self.public_url = (public_url or "").rstrip("/")
        self.ttl_s = ttl_s

    def make_link(self, hint: str | None = None) -> dict:
        if not self.public_url:
            raise AdError("Upload-Links gibt es nur im Server-Betrieb (KA_PUBLIC_URL fehlt).")
        exp = int(time.time()) + self.ttl_s
        batch = f"upload-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        payload = _b64(json.dumps({"exp": exp, "b": batch, "h": (hint or "")[:60]}).encode())
        sig = _b64(hmac.new(self.secret, payload.encode(), hashlib.sha256).digest())
        return {"url": f"{self.public_url}/upload/{payload}.{sig}", "ordner": f"eingang/{batch}",
                "gueltig_bis": datetime.fromtimestamp(exp).strftime("%H:%M")}

    def check(self, token: str) -> dict | None:
        if "." not in token:
            return None
        payload, sig = token.rsplit(".", 1)
        expected = _b64(hmac.new(self.secret, payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, expected):
            return None
        try:
            data = json.loads(_unb64(payload))
        except ValueError:
            return None
        return data if data.get("exp", 0) > time.time() else None

    async def handle(self, request: Request) -> Response:
        data = self.check(request.path_params.get("token", ""))
        if not data:
            return _page("<p>Link ungültig oder abgelaufen. Bitte in Claude einen neuen Upload-Link anfordern.</p>", 403)
        if request.method == "GET":
            return _page(_FORM.format(hint=escape(data.get("h") or "")))
        form = await request.form(max_files=MAX_FILES, max_fields=5, max_part_size=MAX_FILE_BYTES)
        saved, errors = [], []
        for item in form.getlist("files"):
            if not hasattr(item, "read"):
                continue
            content = await item.read()
            if len(content) > MAX_FILE_BYTES:
                errors.append(f"{item.filename}: zu groß")
                continue
            try:
                saved.append(photos.save_upload(self.root, data["b"], item.filename or "foto.jpg", content).name)
            except AdError as exc:
                errors.append(str(exc))
        body = f"<p><b>{len(saved)} Foto(s) hochgeladen.</b> Zurück zu Claude und z. B. „Fotos sind da“ schreiben.</p>"
        if errors:
            body += "<p class='err'>" + "<br>".join(escape(e) for e in errors) + "</p>"
        body += _FORM.format(hint="Weitere Fotos hinzufügen:")
        return _page(body, 200 if saved or not errors else 400)


_FORM = """<p>{hint}</p><form method="post" enctype="multipart/form-data">
<input type="file" name="files" accept="image/*" multiple required>
<button type="submit">Hochladen</button></form>
<p style="color:#666;font-size:.9rem">Reihenfolge egal – das Titelbild schlägt Claude vor. GPS-Daten werden bei der Übernahme entfernt.</p>"""

_SHELL = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Fotos hochladen</title>
<style>body{{font-family:system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem}}
input,button{{font-size:1.1rem;width:100%;padding:.7rem;margin:.4rem 0;box-sizing:border-box}}.err{{color:#b00020}}</style>
</head><body><h2>Fotos für Kleinanzeigen</h2>{body}</body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_SHELL.format(body=body), status_code=status,
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"})
