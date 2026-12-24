"""Fotos leicht verbessern (optional, KA_PHOTO_ENHANCE bzw. take_photos(enhance=true)).

Bewusst zurückhaltend: Der Artikel soll so aussehen, wie er ist. Es wird nichts retuschiert, freigestellt oder
zugeschnitten, und es gibt keine eigene Sättigungsstufe.

1. Farbprofil (z. B. Display P3 vom Handy) nach sRGB umrechnen, weil ohne Profil gespeichert wird.
2. Weißabgleich nur anhand heller, fast unbunter Flächen (helle Wand, Fensterlicht). Gibt es davon zu wenige,
   entfällt er - sonst würde ein farbiger Untergrund die Farbe des Artikels verschieben.
3. Kontrast mit einer gemeinsamen Kurve für alle Kanäle (keine Farbverschiebung je Kanal), Stärke begrenzt.
4. Dunkle Bilder leicht aufhellen, zum Schluss leicht schärfen.
"""

from __future__ import annotations

import io

from PIL import Image, ImageCms, ImageFilter

GAIN_MIN, GAIN_MAX = 0.85, 1.15  # Weißabgleich je Kanal
NEUTRAL_SAT = 0.18               # (max-min)/max, darunter gilt ein Pixel als fast unbunt
NEUTRAL_MIN_LUMA = 120
NEUTRAL_MIN_SHARE = 0.05         # Anteil am ganzen Bild
CLIP_SHARE = 0.005               # Anteil, der bei der Kontrastkurve an jedem Ende abgeschnitten werden darf
MAX_BLACK, MIN_WHITE = 30, 215   # weiter wird nie gestreckt
MIN_RANGE = 40                   # fast einfarbige Bilder nicht strecken
DARK_MEDIAN = 100
GAMMA_MIN, GAMMA_MAX = 1.08, 1.15
SHARPEN = ImageFilter.UnsharpMask(radius=1.2, percent=60, threshold=3)


def to_srgb(img: Image.Image, icc: bytes | None) -> Image.Image:
    """RGB-Bild mit eingebettetem Profil nach sRGB umrechnen. Ohne oder mit unpassendem Profil: unverändert."""
    if not icc or img.mode != "RGB":
        return img
    try:
        profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        if profile.profile.xcolor_space.strip() != "RGB":
            return img
        out = ImageCms.profileToProfile(img, profile, ImageCms.createProfile("sRGB"), outputMode="RGB")
    except (ImageCms.PyCMSError, OSError, ValueError):
        return img
    return out or img


def _luma(r: float, g: float, b: float) -> float:
    return 0.299 * r + 0.587 * g + 0.114 * b


def white_balance_gains(img: Image.Image) -> tuple[float, float, float] | None:
    """Faktoren für R, G, B aus den hellen, fast unbunten Flächen - oder None, wenn es davon zu wenige gibt."""
    small = img.copy()
    small.thumbnail((160, 160), Image.Resampling.BOX)
    raw = small.tobytes()
    pixels = list(zip(raw[0::3], raw[1::3], raw[2::3], strict=True))
    bright = sorted(_luma(*p) for p in pixels)[int(len(pixels) * 0.6)]
    limit = max(bright, NEUTRAL_MIN_LUMA)
    neutral = [p for p in pixels
               if _luma(*p) >= limit and max(p) < 250 and (max(p) - min(p)) / max(p) <= NEUTRAL_SAT]
    if len(neutral) < NEUTRAL_MIN_SHARE * len(pixels):
        return None
    mean = [sum(p[c] for p in neutral) / len(neutral) for c in range(3)]
    target = _luma(*mean)
    r, g, b = (min(GAIN_MAX, max(GAIN_MIN, target / m)) for m in mean)
    return r, g, b


def _percentile(hist: list[int], share: float) -> int:
    limit, seen = share * sum(hist), 0
    for value, count in enumerate(hist):
        seen += count
        if seen > limit:
            return value
    return 255


def tone_curve(gray: Image.Image) -> list[int]:
    """Eine Kurve für alle Kanäle: begrenzte Kontraststreckung, bei dunklen Bildern dazu ein leichtes Aufhellen."""
    hist = gray.histogram()
    lo, hi = _percentile(hist, CLIP_SHARE), _percentile(hist, 1 - CLIP_SHARE)
    if hi - lo < MIN_RANGE:
        lo, hi = 0, 255
    else:
        lo, hi = min(lo, MAX_BLACK), max(hi, MIN_WHITE)
    median = _percentile(hist, 0.5)
    gamma = 1.0
    if median < DARK_MEDIAN:
        gamma = GAMMA_MIN + (GAMMA_MAX - GAMMA_MIN) * min(1.0, (DARK_MEDIAN - median) / 50)
    return [round(255 * min(1.0, max(0.0, (v - lo) / (hi - lo))) ** (1 / gamma)) for v in range(256)]


def enhance(img: Image.Image, icc: bytes | None = None) -> Image.Image:
    """Verbesserte Kopie liefern; ``img`` (RGB oder L, schon ausgerichtet und verkleinert) bleibt unverändert."""
    if img.mode == "L":
        return img.point(tone_curve(img)).filter(SHARPEN)
    out = to_srgb(img, icc)
    gains = white_balance_gains(out)
    if gains:
        out = out.point([min(255, round(v * g)) for g in gains for v in range(256)])
    return out.point(tone_curve(out.convert("L")) * 3).filter(SHARPEN)
