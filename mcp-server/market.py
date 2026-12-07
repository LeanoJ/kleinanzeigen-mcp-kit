"""Vergleichsangebote auf kleinanzeigen.de lesen (nur lesend, gedrosselt, mit Cache).

Liefert Angebots- (keine Verkaufs-)preise vergleichbarer Anzeigen inkl. Statistik.
Läuft von der Heim-IP des Servers aus; maximal eine Anfrage pro MIN_INTERVAL Sekunden.
"""

from __future__ import annotations

import json
import re
import statistics
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

BASE = "https://www.kleinanzeigen.de"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/157.0.0.0 Safari/537.36")
MIN_INTERVAL = 6.0
CACHE_TTL = 30 * 60

ARTICLE_RE = re.compile(r'(?s)<article[^>]*data-adid="(\d+)"[^>]*?(?:data-href="([^"]*)")?[^>]*>(.*?)</article>')
LDJSON_RE = re.compile(r'(?s)<script type="application/ld\+json">(.*?)</script>')
SCRIPT_RE = re.compile(r"(?s)<script.*?</script>|<style.*?</style>")
TAG_RE = re.compile(r"<[^>]+>")
PRICE_RE = re.compile(r"^(?:(\d{1,3}(?:\.\d{3})+|\d+)\s*€)?\s*(VB)?$")
PLZ_RE = re.compile(r"^\d{5}\s+\S")
DATE_RE = re.compile(r"^(Heute|Gestern|\d{2}\.\d{2}\.\d{4})")

_lock = threading.Lock()
_last_request = 0.0
_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def search_url(query: str) -> str:
    words = re.sub(r"[^\w\s-]", " ", query.lower()).split()
    if not words:
        raise ValueError("Leerer Suchbegriff.")
    return f"{BASE}/s-{urllib.parse.quote('-'.join(words))}/k0"


def _fetch(url: str) -> str:
    global _last_request
    with _lock:
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "de-DE,de;q=0.9",
                                               "Accept": "text/html,application/xhtml+xml"})
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - feste https-Basis-URL
        return resp.read().decode("utf-8", errors="replace")


def _segments(html: str) -> list[str]:
    text = TAG_RE.sub("\n", SCRIPT_RE.sub("", html))
    return [s.strip().replace("&nbsp;", " ") for s in text.split("\n") if s.strip()]


def parse_results(html: str) -> list[dict[str, Any]]:
    ads = []
    for ad_id, href, body in ARTICLE_RE.findall(html):
        title = None
        for block in LDJSON_RE.findall(body):
            try:
                title = json.loads(block).get("title") or title
            except ValueError:
                pass
        segs = _segments(body)
        price_text = next((s for s in segs if "€" in s or s in ("VB", "Zu verschenken")), None)
        price_eur, vb = None, False
        if price_text:
            m = PRICE_RE.match(price_text.replace(" ", " "))
            if m:
                price_eur = int(m.group(1).replace(".", "")) if m.group(1) else None
                vb = bool(m.group(2))
        ads.append({
            "id": int(ad_id),
            "titel": title or next((s for s in segs if len(s) > 15 and not PLZ_RE.match(s)), None),
            "preis": price_text,
            "preis_eur": price_eur,
            "vb": vb,
            "verschenken": price_text == "Zu verschenken",
            "ort": next((s for s in segs if PLZ_RE.match(s)), None),
            "datum": next((s for s in segs if DATE_RE.match(s)), None),
            "versand": any(s.startswith("Versand möglich") for s in segs),
            "url": BASE + href if href else f"{BASE}/s-anzeige/{ad_id}",
        })
    return ads


def stats(prices: list[int]) -> dict[str, Any]:
    if not prices:
        return {"anzahl_mit_preis": 0}
    return {"anzahl_mit_preis": len(prices), "min": min(prices), "max": max(prices),
            "median": statistics.median(prices), "mittel": round(statistics.mean(prices))}


def market_prices(query: str, own_ids: set[int] | None = None, max_results: int = 25,
                  fetch=_fetch) -> dict[str, Any]:
    url = search_url(query)
    now = time.monotonic()
    if url in _cache and now - _cache[url][0] < CACHE_TTL:
        data = _cache[url][1]
    else:
        data = {"angebote": parse_results(fetch(url))}
        _cache[url] = (now, data)
    own_ids = own_ids or set()
    offers = [dict(a, eigene=a["id"] in own_ids) for a in data["angebote"]][:max_results]
    foreign = [a for a in offers if not a["eigene"] and a["preis_eur"] is not None and not a["verschenken"]]
    return {
        "suche": query,
        "url": url,
        "anzahl": len(offers),
        "angebote": offers,
        "statistik_fremde_angebote": stats([a["preis_eur"] for a in foreign]),
        "hinweis": "Angebotspreise (Wunschpreise), keine Verkaufspreise. Nur vergleichbare Treffer "
                   "(gleiches Modell/Zustand) für den Preisvorschlag verwenden.",
    }
