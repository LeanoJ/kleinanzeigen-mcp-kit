"""Lokale Anzeigendateien: lesen, validieren, mergen, archivieren - ohne Bot-Aufruf.

Struktur: anzeigen/<slug>/ad_<slug>.yaml + anzeigen/<slug>/bilder/*
Archiv:   anzeigen/_archiv/<slug>[-JJJJMMTT]/   (nicht im ad_files-Glob)
Abgelaufen: anzeigen/_abgelaufen/<slug>[-JJJJMMTT]/ + abgelaufen.json (optional, KA_KEEP_EXPIRED) - online
          abgelaufene/entfernte Anzeigen, die sich mit restore_expired wieder als Entwurf einstellen lassen.
Entwurf:  Anzeige ohne ``id`` (neue Anzeigen werden immer mit ``active: false`` angelegt).
"""

from __future__ import annotations

import copy
import difflib
import io
import json
import re
import shutil
import unicodedata
from dataclasses import dataclass
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.scalarstring import LiteralScalarString

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}[a-z0-9]$")  # 2-50 Zeichen
BOT_MANAGED = ("id", "created_on", "updated_on", "content_hash", "repost_count", "price_reduction_count")
# Felder, die an der früheren Online-Anzeige hängen und beim erneuten Einstellen entfallen
ONLINE_BOUND = ("id", "created_on", "updated_on", "content_hash", "online_state", "expires_on")
EXPIRED_DIR = "_abgelaufen"
EXPIRED_META = "abgelaufen.json"
ORIGINALS_DIR = "_original"  # unverbesserte Fotos in bilder/_original/, nie Teil der Anzeige
NOT_SETTABLE = frozenset(BOT_MANAGED) | {"active"}
SCHEMA_LINE = ("yaml-language-server: $schema=https://raw.githubusercontent.com/Second-Hand-Friends/"
               "kleinanzeigen-bot/main/schemas/ad.schema.json")
CANONICAL_ORDER = [
    "active", "type", "title", "description", "description_prefix", "description_suffix", "category",
    "special_attributes", "price", "price_type", "auto_price_reduction", "repost_count", "price_reduction_count",
    "shipping_type", "shipping_costs", "shipping_options", "sell_directly", "images", "contact",
    "republication_interval", "id", "created_on", "updated_on", "content_hash",
]
SIZE_GROUPS = {
    "S": {"DHL_2", "Hermes_Päckchen", "Hermes_S"},
    "M": {"DHL_5", "Hermes_M"},
    "L": {"DHL_10", "DHL_20", "DHL_31,5", "Hermes_L"},
}
ALL_SHIPPING_OPTIONS = set().union(*SIZE_GROUPS.values())
CONDITIONS = {"new", "like_new", "ok", "alright", "defect"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif"}
MAX_DESCRIPTION = 4000
MAX_IMAGES = 20

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.I)
IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")
PHONE_RE = re.compile(r"(?<![\w-])(?:\+49|0049|0)[\s/-]?[1-9](?:[\s/-]?\d){6,12}(?![\w-])")
EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF]")
TRANSLIT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "Ä": "ae", "Ö": "oe", "Ü": "ue"})


class AdError(ValueError):
    """Fachlicher Fehler (Slug unbekannt, verbotenes Feld, ...)."""


def make_yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def to_plain(data: Any) -> Any:
    """ruamel-Objekte -> reine Python-Typen (für jsonschema / JSON-Ausgabe)."""
    return json.loads(json.dumps(data, default=str))


def slugify(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text.translate(TRANSLIT)).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(text) > max_len:
        cut = text[:max_len]
        at_boundary = text[max_len] == "-"
        text = cut if at_boundary or "-" not in cut[10:] else cut.rsplit("-", 1)[0]
    return text.strip("-") or "anzeige"


def natural_key(s: str) -> list:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def issue(level: str, field_: str, msg: str) -> dict[str, str]:
    return {"level": level, "field": field_, "msg": msg}


@dataclass
class AdStore:
    root: Path

    # ------------------------------------------------------------------ basics

    @property
    def anz_dir(self) -> Path:
        return self.root / "anzeigen"

    @cached_property
    def schema_validator(self) -> Draft202012Validator:
        schema = json.loads((Path(__file__).parent / "schemas" / "ad.schema.json").read_text(encoding="utf-8"))
        return Draft202012Validator(schema)

    @cached_property
    def schema_properties(self) -> set[str]:
        return set(self.schema_validator.schema["properties"])

    def ad_defaults(self) -> dict[str, Any]:
        data = make_yaml().load((self.root / "config.yaml").read_text(encoding="utf-8"))
        return to_plain(data.get("ad_defaults") or {})

    def suffix_text(self) -> str:
        p = self.root / "vorlagen" / "beschreibung-suffix.txt"
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    def slugs(self) -> list[str]:
        if not self.anz_dir.exists():
            return []
        return sorted(p.name for p in self.anz_dir.iterdir()
                      if p.is_dir() and not p.name.startswith(("_", ".")) and any(p.glob("ad_*.yaml")))

    def ad_dir(self, slug: str) -> Path:
        if not slug or any(c in slug for c in "/\\") or slug in {".", ".."} or slug.startswith(("_", ".")):
            raise AdError(f"Ungültiger Slug: {slug!r}")
        return self.anz_dir / slug

    def ad_file(self, slug: str) -> Path:
        d = self.ad_dir(slug)
        preferred = d / f"ad_{slug}.yaml"
        if preferred.is_file():
            return preferred
        files = sorted(d.glob("ad_*.yaml"))
        if len(files) == 1:
            return files[0]
        if not files:
            raise AdError(f"Anzeige '{slug}' nicht gefunden. Vorhanden: {', '.join(self.slugs()) or '-'}")
        raise AdError(f"Mehrere Anzeigendateien in {d.name}/: {[f.name for f in files]}")

    def resolve(self, ident: str | int) -> str:
        """Slug oder Anzeigen-ID -> Slug."""
        ident = str(ident).strip()
        if ident.isdigit():
            for slug in self.slugs():
                if str(self.load(slug)[1].get("id") or "") == ident:
                    return slug
            raise AdError(f"Keine lokale Anzeige mit ID {ident}.")
        if ident in self.slugs():
            return ident
        close = difflib.get_close_matches(ident, self.slugs(), n=3, cutoff=0.4)
        raise AdError(f"Anzeige '{ident}' nicht gefunden." + (f" Meintest du: {', '.join(close)}?" if close else ""))

    def load(self, slug: str) -> tuple[Path, CommentedMap, str]:
        path = self.ad_file(slug)
        text = path.read_text(encoding="utf-8")
        data = make_yaml().load(text)
        if not isinstance(data, CommentedMap):
            raise AdError(f"{path.name} ist keine YAML-Mapping-Datei.")
        return path, data, text

    @staticmethod
    def dump(data: CommentedMap) -> str:
        buf = io.StringIO()
        make_yaml().dump(data, buf)
        return buf.getvalue()

    def write(self, path: Path, data: CommentedMap) -> str:
        text = self.dump(data)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        tmp.replace(path)
        return text

    @staticmethod
    def status_of(data: dict) -> str:
        if not data.get("id"):
            return "entwurf"
        return "online" if data.get("active", True) is not False else "online (lokal inaktiv)"

    # ------------------------------------------------------------------ images

    def resolve_images(self, ad_path: Path, data: dict) -> tuple[list[dict], list[dict]]:
        """Wie der Bot: Muster relativ zur Anzeigendatei, je Muster sortiert, dedupliziert."""
        found: list[Path] = []
        issues: list[dict] = []
        for pattern in data.get("images") or []:
            pattern = str(pattern)
            matches = sorted(ad_path.parent.glob(pattern), key=lambda p: natural_key(p.name)) \
                if any(c in pattern for c in "*?[") else [ad_path.parent / pattern]
            matches = [m for m in matches if m.is_file()]
            internal = [m for m in matches
                        if any(part.startswith("_") for part in m.relative_to(ad_path.parent).parts[:-1])]
            if internal:  # der Bot würde sie hochladen -> Fehler statt stillschweigend weglassen
                issues.append(issue("error", "images", f"'{pattern}' erfasst interne Dateien (z. B. "
                                                       f"{internal[0].relative_to(ad_path.parent).as_posix()})"))
                matches = [m for m in matches if m not in internal]
            elif not matches:
                issues.append(issue("blocker", "images", f"Kein Bild gefunden für '{pattern}'"))
            for m in matches:
                if m.suffix.lower() not in IMAGE_EXT:
                    issues.append(issue("error", "images", f"Dateityp nicht unterstützt: {m.name}"))
                if m not in found:
                    found.append(m)
        out = [{"path": m.relative_to(ad_path.parent).as_posix(), "kb": round(m.stat().st_size / 1024)} for m in found]
        if not found:
            issues.append(issue("warning", "images", "Keine Bilder - Anzeigen ohne Fotos verkaufen deutlich schlechter."))
        if len(found) > MAX_IMAGES:
            issues.append(issue("error", "images", f"{len(found)} Bilder, maximal {MAX_IMAGES} erlaubt."))
        return out, issues

    def default_image_list(self, ad_dir: Path) -> list[str]:
        bilder = ad_dir / "bilder"
        if not bilder.is_dir():
            return []
        files = [p for p in bilder.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXT]
        return [f"bilder/{p.name}" for p in sorted(files, key=lambda p: natural_key(p.name))]

    # ------------------------------------------------------------------ validation

    def validate(self, ad_path: Path, data: dict) -> list[dict]:
        plain = to_plain(data)
        defaults = self.ad_defaults()
        issues: list[dict] = []

        for err in sorted(self.schema_validator.iter_errors(plain), key=lambda e: list(e.path)):
            where = ".".join(str(p) for p in err.path) or "(datei)"
            if err.validator == "required":
                missing = re.findall(r"'(\w+)' is a required property", err.message)
                issues.append(issue("blocker", missing[0] if missing else where, f"Pflichtfeld fehlt: {err.message}"))
            else:
                issues.append(issue("error", where, err.message))

        title = str(plain.get("title") or "")
        desc = str(plain.get("description") or "")
        prefix = plain.get("description_prefix") or defaults.get("description_prefix") or ""
        suffix = plain.get("description_suffix") or defaults.get("description_suffix") or ""
        final_len = len(prefix) + len(desc) + len(suffix)
        if final_len > MAX_DESCRIPTION:
            issues.append(issue("error", "description", f"Beschreibung {final_len} Zeichen, maximal {MAX_DESCRIPTION}."))

        for fld, text in (("title", title), ("description", desc)):
            if EMAIL_RE.search(text):
                issues.append(issue("error", fld, "Enthält eine E-Mail-Adresse - nicht erlaubt."))
            if IBAN_RE.search(text):
                issues.append(issue("error", fld, "Enthält Bankdaten (IBAN) - nicht erlaubt."))
            if PHONE_RE.search(text):
                issues.append(issue("warning", fld, f"Sieht aus wie eine Telefonnummer: '{PHONE_RE.search(text).group(0)}' - bitte prüfen/entfernen."))
            if EMOJI_RE.search(text):
                issues.append(issue("warning", fld, "Enthält Emojis - laut Hausregeln vermeiden."))
        letters = [c for c in title if c.isalpha()]
        if len(letters) > 12 and sum(c.isupper() for c in letters) / len(letters) > 0.6:
            issues.append(issue("warning", "title", "Überwiegend Großbuchstaben - laut Hausregeln vermeiden."))

        price, price_type = plain.get("price"), plain.get("price_type") or defaults.get("price_type")
        if price_type == "GIVE_AWAY" and price is not None:
            issues.append(issue("error", "price", "Bei GIVE_AWAY (zu verschenken) keinen Preis angeben."))
        if price_type == "FIXED" and price is None:
            issues.append(issue("blocker", "price", "Festpreis ohne Preis."))
        if price is None and price_type in (None, "NEGOTIABLE"):
            issues.append(issue("warning", "price", "Kein Preis gesetzt (VB ohne Betrag)."))

        ship_type = plain.get("shipping_type") or defaults.get("shipping_type")
        options = plain.get("shipping_options") or []
        unknown = [o for o in options if o not in ALL_SHIPPING_OPTIONS]
        if unknown:
            issues.append(issue("error", "shipping_options", f"Unbekannte Versandoption(en): {unknown}. Erlaubt: {sorted(ALL_SHIPPING_OPTIONS)}"))
        groups = {g for g, opts in SIZE_GROUPS.items() for o in options if o in opts}
        if len(groups) > 1:
            issues.append(issue("error", "shipping_options", f"Optionen aus mehreren Größengruppen ({sorted(groups)}) - nur eine Gruppe S/M/L erlaubt."))
        if ship_type == "SHIPPING" and not options:
            if plain.get("shipping_costs") is not None:
                issues.append(issue("blocker", "shipping_costs", "Veraltete individuelle Versandkosten ohne shipping_options - Bot verweigert Veröffentlichen/Aktualisieren. shipping_costs entfernen (None) und shipping_options setzen."))
            else:
                issues.append(issue("blocker", "shipping_options", "Versand ohne shipping_options - bitte Paketgröße wählen, z. B. ['DHL_2', 'Hermes_Päckchen']."))
        elif plain.get("shipping_costs") is not None:
            issues.append(issue("warning", "shipping_costs", "shipping_costs ist veraltet und kann entfernt werden."))
        if options and ship_type != "SHIPPING":
            issues.append(issue("warning", "shipping_options", f"shipping_options gesetzt, aber shipping_type ist {ship_type}."))
        if plain.get("sell_directly") and not (ship_type == "SHIPPING" and options and price_type in ("FIXED", "NEGOTIABLE")):
            issues.append(issue("error", "sell_directly", "Direkt kaufen nur mit SHIPPING, shipping_options und Preisart FIXED/NEGOTIABLE."))

        cond = (plain.get("special_attributes") or {}).get("condition_s")
        if cond is not None and cond not in CONDITIONS:
            issues.append(issue("warning", "special_attributes.condition_s", f"Unüblicher Zustandswert '{cond}' (üblich: {sorted(CONDITIONS)})."))

        _, img_issues = self.resolve_images(ad_path, plain)
        issues += img_issues
        return issues

    # ------------------------------------------------------------------ read views

    def summary(self, slug: str) -> dict[str, Any]:
        path, data, _ = self.load(slug)
        defaults = self.ad_defaults()
        images, _ = self.resolve_images(path, data)
        return {
            "slug": slug,
            "title": data.get("title"),
            "price": data.get("price"),
            "price_type": data.get("price_type") or defaults.get("price_type"),
            "status": self.status_of(data),
            "id": data.get("id"),
            "images": len(images),
            "shipping": self._shipping_text(data, defaults),
        }

    @staticmethod
    def _shipping_text(data: dict, defaults: dict) -> str:
        t = data.get("shipping_type") or defaults.get("shipping_type")
        opts = list(data.get("shipping_options") or [])
        if t == "SHIPPING":
            return "Versand: " + (", ".join(opts) if opts else "OHNE Optionen")
        return {"PICKUP": "nur Abholung", "NOT_APPLICABLE": "keine Angabe"}.get(t, str(t))

    def detail(self, slug: str) -> dict[str, Any]:
        path, data, text = self.load(slug)
        defaults = self.ad_defaults()
        plain = to_plain(data)
        images, _ = self.resolve_images(path, data)
        prefix = plain.get("description_prefix") or defaults.get("description_prefix") or ""
        suffix = plain.get("description_suffix") or defaults.get("description_suffix") or ""
        final_desc = (prefix + (plain.get("description") or "") + suffix).replace("@", "(at)")
        issues = self.validate(path, data)
        out = {
            **self.summary(slug),
            "file": path.relative_to(self.root).as_posix(),
            "url": f"https://www.kleinanzeigen.de/s-anzeige/{data['id']}" if data.get("id") else None,
            "title_length": len(str(data.get("title") or "")),
            "category": plain.get("category"),
            "special_attributes": plain.get("special_attributes"),
            "image_files": images,
            "description_final": final_desc,
            "description_length": len(final_desc),
            "issues": issues,
            "publishable": not any(i["level"] in ("error", "blocker") for i in issues),
            "yaml": text,
        }
        return out

    # ------------------------------------------------------------------ write

    def _set_key(self, data: CommentedMap, key: str, value: Any) -> None:
        if key in data:
            data[key] = value
            return
        order = {k: i for i, k in enumerate(CANONICAL_ORDER)}
        my = order.get(key, len(order))
        pos = len(data)
        for i, existing in enumerate(data.keys()):
            if order.get(existing, len(order)) > my:
                pos = i
                break
        data.insert(pos, key, value)

    @staticmethod
    def _normalize_value(key: str, value: Any) -> Any:
        if key == "description" and isinstance(value, str):
            text = "\n".join(line.rstrip() for line in value.replace("\r\n", "\n").split("\n")).strip()
            return LiteralScalarString(text) if "\n" in text else text
        if isinstance(value, list):
            seq = CommentedSeq(value)
            return seq
        if isinstance(value, dict):
            return CommentedMap(value)
        return value

    def _merge(self, data: CommentedMap, fields: dict[str, Any]) -> None:
        for key, value in fields.items():
            if value is None:
                data.pop(key, None)
            elif isinstance(value, dict) and isinstance(data.get(key), dict):
                target = data[key]
                for sub_k, sub_v in value.items():
                    if sub_v is None:
                        target.pop(sub_k, None)
                    else:
                        target[sub_k] = sub_v
            else:
                self._set_key(data, key, self._normalize_value(key, value))

    def save(self, slug: str, fields: dict[str, Any], append_suffix: bool | None = None) -> dict[str, Any]:
        if not isinstance(fields, dict) or not fields:
            raise AdError("fields muss ein nicht-leeres Objekt sein.")
        forbidden = sorted(set(fields) & NOT_SETTABLE)
        if forbidden:
            raise AdError(f"Diese Felder verwaltet der Bot bzw. publish/delete selbst und dürfen nicht gesetzt werden: {forbidden}")
        unknown = sorted(set(fields) - self.schema_properties)
        if unknown:
            raise AdError(f"Unbekannte Felder: {unknown}. Erlaubt: {sorted(self.schema_properties - NOT_SETTABLE)}")
        if fields.get("shipping_costs") is not None:
            raise AdError("shipping_costs ist veraltet - nur Entfernen (None) erlaubt; stattdessen shipping_options nutzen.")

        ad_dir = self.ad_dir(slug)
        exists = ad_dir.is_dir() and any(ad_dir.glob("ad_*.yaml"))
        created_dirs: list[Path] = []
        if exists:
            path, data, old_text = self.load(slug)
        else:
            if not SLUG_RE.match(slug):
                raise AdError("Slug für neue Anzeigen: nur a-z, 0-9 und '-', 2-50 Zeichen (z. B. 'ram-64gb-ddr4').")
            path, old_text = ad_dir / f"ad_{slug}.yaml", ""
            data = CommentedMap()
            data.yaml_set_start_comment(SCHEMA_LINE)
            data["active"] = False
            data["type"] = "OFFER"
        before = copy.deepcopy(to_plain(data))

        self._merge(data, fields)

        if append_suffix is None:
            append_suffix = not exists
        suffix = self.suffix_text()
        desc = data.get("description")
        if append_suffix and suffix and isinstance(desc, str) and suffix not in desc:
            self._set_key(data, "description", self._normalize_value("description", f"{desc.rstrip()}\n\n{suffix}"))

        if not exists and "images" not in fields:
            imgs = self.default_image_list(ad_dir)
            if imgs:
                self._set_key(data, "images", CommentedSeq(imgs))

        issues = self.validate(path, data)
        errors = [i for i in issues if i["level"] == "error"]
        new_text = self.dump(data)
        diff = "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True),
                                            "vorher", "nachher", n=2))
        if errors:
            return {"saved": False, "slug": slug, "errors": errors, "issues": issues, "diff": diff,
                    "hinweis": "Nichts gespeichert - erst die Fehler beheben."}

        if before == to_plain(data) and exists:
            return {"saved": False, "slug": slug, "unchanged": True, "issues": issues}

        for d in (ad_dir, ad_dir / "bilder"):
            if not d.exists():
                d.mkdir(parents=True)
                created_dirs.append(d)
        self.write(path, data)
        return {
            "saved": True,
            "slug": slug,
            "created": not exists,
            "file": path.relative_to(self.root).as_posix(),
            "status": self.status_of(data),
            "diff": diff,
            "issues": issues,
            "publishable": not any(i["level"] in ("error", "blocker") for i in issues),
            "bilder_ordner": (ad_dir / "bilder").relative_to(self.root).as_posix(),
        }

    def set_managed(self, slug: str, key: str, value: Any) -> None:
        """Nur für publish/activate/delete-Abläufe des Servers (nicht für save_ad)."""
        if key != "active":
            raise AdError("set_managed nur für 'active'.")
        path, data, _ = self.load(slug)
        self._set_key(data, key, value)
        self.write(path, data)

    def verify_copy(self, slug: str) -> Path:
        """Kopie mit active: true im selben Ordner (relative Bildpfade bleiben gültig).
        Name passt bewusst NICHT auf ad_*.yaml, damit ein Rest nie vom normalen Glob erfasst wird."""
        path, data, _ = self.load(slug)
        data = copy.deepcopy(data)
        data["active"] = True
        copy_path = path.parent / f".verify-{slug}.yaml"
        copy_path.write_text(self.dump(data), encoding="utf-8", newline="\n")
        return copy_path

    def archive(self, slug: str) -> Path:
        src = self.ad_dir(slug)
        dest_root = self.anz_dir / "_archiv"
        dest_root.mkdir(parents=True, exist_ok=True)
        dest = dest_root / slug
        if dest.exists():
            base = f"{slug}-{date.today():%Y%m%d}"
            dest, n = dest_root / base, 2
            while dest.exists():
                dest, n = dest_root / f"{base}-{n}", n + 1
        shutil.move(str(src), str(dest))
        return dest

    # ------------------------------------------------------------------ abgelaufene Anzeigen

    @property
    def expired_dir(self) -> Path:
        return self.anz_dir / EXPIRED_DIR

    def park_expired(self, slug: str, info: dict[str, Any]) -> Path:
        """Online abgelaufene/entfernte Anzeige samt Bildern unverändert nach anzeigen/_abgelaufen/ legen."""
        src = self.ad_dir(slug)
        _, data, _ = self.load(slug)
        self.expired_dir.mkdir(parents=True, exist_ok=True)
        dest = self.expired_dir / slug
        if dest.exists():
            base = f"{slug}-{date.today():%Y%m%d}"
            dest, n = self.expired_dir / base, 2
            while dest.exists():
                dest, n = self.expired_dir / f"{base}-{n}", n + 1
        shutil.move(str(src), str(dest))
        meta = {"slug": slug, "id": data.get("id"), "titel": data.get("title"), "preis": data.get("price"),
                "erkannt_am": date.today().isoformat(), **info}
        (dest / EXPIRED_META).write_text(json.dumps(to_plain(meta), ensure_ascii=False, indent=2) + "\n",
                                         encoding="utf-8", newline="\n")
        return dest

    def expired_entries(self) -> list[dict[str, Any]]:
        if not self.expired_dir.is_dir():
            return []
        out = []
        for d in sorted(self.expired_dir.iterdir()):
            files = sorted(d.glob("ad_*.yaml")) if d.is_dir() else []
            if len(files) != 1:
                continue
            try:
                meta = json.loads((d / EXPIRED_META).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            data = make_yaml().load(files[0].read_text(encoding="utf-8")) or {}
            images, _ = self.resolve_images(files[0], data)
            out.append({"name": d.name, "titel": data.get("title"), "preis": data.get("price"),
                        "frueher_id": data.get("id") or meta.get("id"), "bilder": len(images),
                        "erkannt_am": meta.get("erkannt_am"), "grund": meta.get("grund"),
                        "ablaufdatum": meta.get("ablaufdatum")})
        return to_plain(out)

    def restore_expired(self, name: str, as_draft: bool = True) -> dict[str, Any]:
        """Aufbewahrte Anzeige zurück nach anzeigen/<slug>/ holen.

        as_draft=True: Felder der früheren Online-Anzeige (ID, Hash, Daten) entfernen und ``active: false`` setzen -
        die Anzeige ist dann ein normaler Entwurf für publish_ad. as_draft=False: unverändert zurück (Fehlerkennung)."""
        names = [e["name"] for e in self.expired_entries()]
        if name not in names:
            close = difflib.get_close_matches(str(name), names, n=3, cutoff=0.4)
            raise AdError(f"Keine aufbewahrte Anzeige '{name}'." + (f" Meintest du: {', '.join(close)}?" if close
                          else f" Vorhanden: {', '.join(names) or '-'}"))
        src = self.expired_dir / name
        try:
            meta = json.loads((src / EXPIRED_META).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        base = str(meta.get("slug") or name)
        if not SLUG_RE.match(base):
            base = slugify(base)
        slug, n = base, 2
        while (self.anz_dir / slug).exists():
            slug, n = f"{base}-{n}", n + 1
        dest = self.anz_dir / slug
        shutil.move(str(src), str(dest))
        (dest / EXPIRED_META).unlink(missing_ok=True)
        old_file = sorted(dest.glob("ad_*.yaml"))[0]
        path = dest / f"ad_{slug}.yaml"
        if old_file != path:
            old_file.replace(path)
        _, data, _ = self.load(slug)
        old_id = data.get("id")
        if as_draft:
            for key in ONLINE_BOUND:
                data.pop(key, None)
            self._set_key(data, "active", False)
            self.write(path, data)
        return {"slug": slug, "frueher_id": to_plain(old_id), "status": self.status_of(data),
                "file": path.relative_to(self.root).as_posix()}

    # ------------------------------------------------------------------ import normalization

    def normalize_imports(self) -> list[dict[str, str]]:
        """Vom Bot heruntergeladene Ordner ('{title}_{id}') auf anzeigen/<slug>/ad_<slug>.yaml + bilder/ bringen."""
        changes = []
        if not self.anz_dir.exists():
            return changes
        for d in sorted(self.anz_dir.iterdir()):
            if not d.is_dir() or d.name.startswith(("_", ".")) or SLUG_RE.match(d.name):
                continue
            files = sorted(d.glob("ad_*.yaml"))
            if len(files) != 1:
                continue
            data = make_yaml().load(files[0].read_text(encoding="utf-8"))
            base = slugify(str(data.get("title") or d.name))
            slug, n = base, 2
            while (self.anz_dir / slug).exists():
                slug, n = f"{base}-{n}", n + 1
            new_dir = self.anz_dir / slug
            shutil.move(str(d), str(new_dir))
            ad_path = new_dir / files[0].name
            (new_dir / "bilder").mkdir(exist_ok=True)
            images = data.get("images") or []
            for i, img in enumerate(list(images)):
                name = str(img)
                if "/" in name or "\\" in name or any(c in name for c in "*?["):
                    continue
                src = new_dir / name
                if src.is_file():
                    shutil.move(str(src), str(new_dir / "bilder" / name))
                    images[i] = f"bilder/{name}"
            target = new_dir / f"ad_{slug}.yaml"
            self.write(ad_path, data)
            ad_path.replace(target)
            changes.append({"von": d.name, "nach": slug, "datei": target.relative_to(self.root).as_posix()})
        return changes
