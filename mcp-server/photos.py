"""Fotos aus dem Eingangsordner (oder einem Chat-Anhang) in eine Anzeige übernehmen.

- Eingang: <root>/eingang/ (Fotos mehrerer Produkte gemischt erlaubt)
- Übernahme: EXIF (inkl. GPS) entfernen, Ausrichtung anwenden, auf max. MAX_EDGE px verkleinern,
  als JPEG nach anzeigen/<slug>/bilder/NN.jpg speichern (Reihenfolge = Reihenfolge der Übergabe,
  erstes Bild = Titelbild). Dateien aus dem Eingang werden danach dort gelöscht, andere Quellen bleiben.
- Optional leicht verbessern (enhance.py): die unverbesserte Fassung bleibt dann als bilder/_original/NN.jpg liegen,
  restore_photos holt sie zurück. Der Unterordner gehört nie zu den Bildern der Anzeige.
"""

from __future__ import annotations

import io
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from ads import ORIGINALS_DIR, SLUG_RE, AdError, AdStore, natural_key
from enhance import enhance as enhance_image

try:  # HEIC/HEIF (z. B. iPhone) - optional
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

INBOX_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif"}
MAX_EDGE = 2400
JPEG_QUALITY = 90
NUMBERED = re.compile(r"^(\d{2,3})")


def inbox_dir(root: Path) -> Path:
    return root / "eingang"


def _taken_at(img: Image.Image) -> str | None:
    exif = img.getexif()
    raw = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)  # DateTimeOriginal / DateTime
    if not raw:
        return None
    try:
        return datetime.strptime(str(raw), "%Y:%m:%d %H:%M:%S").isoformat(sep=" ")
    except ValueError:
        return str(raw)


def list_inbox(root: Path) -> list[dict[str, Any]]:
    d = inbox_dir(root)
    if not d.exists():
        return []
    out = []
    files = [p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in INBOX_EXT]
    for p in sorted(files, key=lambda p: natural_key(p.relative_to(d).as_posix())):
        info: dict[str, Any] = {"datei": p.relative_to(d).as_posix(), "pfad": str(p), "kb": round(p.stat().st_size / 1024)}
        try:
            with Image.open(p) as img:
                info["pixel"] = f"{img.width}x{img.height}"
                info["aufgenommen"] = _taken_at(img)
                info["gps"] = bool(img.getexif().get_ifd(0x8825))
        except Exception as exc:  # noqa: BLE001 - defekte Datei melden statt abbrechen
            info["fehler"] = f"nicht lesbar: {exc}"
        out.append(info)
    return out


def _resolve_source(root: Path, name: str, allow_external: bool = True) -> Path:
    p = Path(name)
    if not p.is_absolute():
        p = inbox_dir(root) / name
    p = p.resolve()
    if not allow_external and inbox_dir(root).resolve() not in p.parents:
        raise AdError(f"Im Server-Betrieb nur Fotos aus dem Eingang erlaubt (Upload-Link): {name}")
    if not p.is_file():
        raise AdError(f"Foto nicht gefunden: {name}")
    if p.suffix.lower() not in INBOX_EXT:
        raise AdError(f"Kein unterstütztes Bildformat: {p.name} (erlaubt: {sorted(INBOX_EXT)})")
    anz = (root / "anzeigen").resolve()
    if anz in p.parents:
        raise AdError(f"Foto liegt schon in einer Anzeige: {p}")
    return p


def view_photos(root: Path, files: list[str], max_px: int = 1024) -> list[tuple[str, bytes]]:
    """Fotos verkleinert als JPEG-Bytes liefern, damit Claude sie ansehen kann.
    Erlaubt: Namen aus eingang/ oder Pfade unterhalb von anzeigen/ (relativ zum Projekt)."""
    if not files:
        raise AdError("Keine Fotos angegeben.")
    if len(files) > 12:
        raise AdError("Höchstens 12 Fotos auf einmal ansehen.")
    allowed = [inbox_dir(root).resolve(), (root / "anzeigen").resolve()]
    out = []
    for name in files:
        p = Path(name)
        cand = [p] if p.is_absolute() else [inbox_dir(root) / name, root / name]
        src = next((c.resolve() for c in cand if c.is_file()), None)
        if src is None or not any(a in src.parents for a in allowed) or src.suffix.lower() not in INBOX_EXT:
            raise AdError(f"Foto nicht gefunden oder nicht erlaubt: {name}")
        with Image.open(src) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=80)
        out.append((name, buf.getvalue()))
    return out


def save_upload(root: Path, batch: str, filename: str, data: bytes) -> Path:
    """Hochgeladenes Foto prüfen und in eingang/<batch>/ ablegen (Originaldatei, Übernahme später per take_photos)."""
    ext = Path(filename or "").suffix.lower()
    if ext not in INBOX_EXT:
        raise AdError(f"Kein Bild: {filename}")
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception as exc:  # noqa: BLE001
        raise AdError(f"Bild nicht lesbar: {filename}") from exc
    d = inbox_dir(root) / batch
    d.mkdir(parents=True, exist_ok=True)
    n = len([p for p in d.iterdir() if p.is_file()]) + 1
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(filename).stem)[:40] or "foto"
    target = d / f"{n:02d}-{stem}{ext}"
    target.write_bytes(data)
    return target


def take_photos(store: AdStore, slug: str, files: list[str], allow_external: bool = True,
                enhance: bool = False) -> dict[str, Any]:
    if not files:
        raise AdError("Keine Fotos angegeben.")
    ad_dir = store.ad_dir(slug)
    exists = ad_dir.is_dir() and any(ad_dir.glob("ad_*.yaml"))
    if not exists and not SLUG_RE.match(slug):
        raise AdError("Slug für neue Anzeigen: nur a-z, 0-9 und '-', 2-50 Zeichen (z. B. 'ram-64gb-ddr4').")
    sources = [_resolve_source(store.root, f, allow_external) for f in files]
    if len(set(sources)) != len(sources):
        raise AdError("Ein Foto wurde mehrfach angegeben.")

    bilder = ad_dir / "bilder"
    bilder.mkdir(parents=True, exist_ok=True)
    taken = [*bilder.iterdir(), *(bilder / ORIGINALS_DIR).glob("*.jpg")]
    used = [int(m.group(1)) for p in taken if (m := NUMBERED.match(p.name))]
    next_no = max(used, default=0) + 1
    inbox = inbox_dir(store.root).resolve()

    results, new_paths = [], []
    for src in sources:
        target = bilder / f"{next_no:02d}.jpg"
        next_no += 1
        with Image.open(src) as img:
            had_gps = bool(img.getexif().get_ifd(0x8825))
            img = ImageOps.exif_transpose(img)
            # Farbprofil nur für Bilder merken, die schon in RGB vorliegen (nicht für umgewandelte, z. B. CMYK)
            icc = img.info.get("icc_profile") if img.mode in ("RGB", "RGBA") else None
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            img.thumbnail((MAX_EDGE, MAX_EDGE), Image.Resampling.LANCZOS)
            if enhance:
                original = bilder / ORIGINALS_DIR / target.name
                original.parent.mkdir(exist_ok=True)
                img.save(original, "JPEG", quality=JPEG_QUALITY, optimize=True)
                img = enhance_image(img, icc)
            img.save(target, "JPEG", quality=JPEG_QUALITY, optimize=True)  # ohne exif= -> keine Metadaten
            size = f"{img.width}x{img.height}"
        rel = f"bilder/{target.name}"
        new_paths.append(rel)
        results.append({
            "quelle": src.name, "ziel": f"anzeigen/{slug}/{rel}", "pixel": size,
            "kb_vorher": round(src.stat().st_size / 1024), "kb_nachher": round(target.stat().st_size / 1024),
            "gps_entfernt": had_gps, "verbessert": enhance,
        })
        if inbox in src.parents:
            src.unlink()

    out: dict[str, Any] = {"slug": slug, "fotos": results, "anzeige_existiert": exists}
    if exists:
        _, data, _ = store.load(slug)
        images = [str(i) for i in (data.get("images") or [])]
        out["save"] = store.save(slug, {"images": images + new_paths}, append_suffix=False)
    else:
        out["hinweis"] = "Neue Anzeige: save_ad übernimmt alle Fotos aus bilder/ in dieser Reihenfolge."
    return out


def restore_photos(store: AdStore, slug: str, files: list[str] | None = None) -> dict[str, Any]:
    """Verbesserte Fotos durch die unverbesserte Fassung aus bilder/_original/ ersetzen (files = Namen, sonst alle)."""
    bilder = store.ad_dir(slug) / "bilder"
    originals = {p.name: p for p in (bilder / ORIGINALS_DIR).glob("*.jpg") if p.is_file()}
    if not originals:
        raise AdError(f"Keine Originale zu '{slug}' vorhanden (nur bei Fotos, die beim Übernehmen verbessert wurden).")
    names = [Path(f).name for f in files] if files else sorted(originals, key=natural_key)
    missing = [n for n in names if n not in originals or not (bilder / n).is_file()]
    if missing:
        raise AdError(f"Kein Original oder kein Foto: {', '.join(missing)}. Vorhanden: {', '.join(sorted(originals))}")
    for n in names:
        shutil.copyfile(originals[n], bilder / n)
    return {"slug": slug, "zurueckgesetzt": [f"anzeigen/{slug}/bilder/{n}" for n in names]}
