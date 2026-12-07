import json
import os
import sys
from pathlib import Path

import pytest

from runner import ENV_PASS, ENV_USER, Runner


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Tests unabhängig von der Umgebung halten: im Container setzt das Image KA_* (z. B. KA_TRANSPORT=http,
    KA_AUTH_FILE, KA_INTERACTIVE) - die dürfen weder Tests noch gestartete Server-Prozesse beeinflussen."""
    for key in list(os.environ):
        if key.startswith(("KA_", "FAKE_BOT_", "FAKE_KR_", "KLEINANZEIGEN_BOT_")):
            monkeypatch.delenv(key, raising=False)

TESTS = Path(__file__).resolve().parent
FAKE_BOT = TESTS / "fake_bot.py"
TEST_USER = "tester@example.org"
TEST_PASS = "s3cr3t-Passw0rt!"

CONFIG = """\
# Test-Config
ad_files:
  - ./anzeigen/*/ad_*.yaml
ad_defaults:
  active: true
  type: OFFER
  description_prefix: ''
  description_suffix: ''
  price_type: NEGOTIABLE
  shipping_type: SHIPPING
  contact:
    name: Test
    zipcode: '12345'
download:
  dir: ./anzeigen
login:
  username: "${KLEINANZEIGEN_BOT_USERNAME}"
  password: "${KLEINANZEIGEN_BOT_PASSWORD}"
"""

ONLINE_AD = """\
# yaml-language-server: $schema=https://raw.githubusercontent.com/Second-Hand-Friends/kleinanzeigen-bot/refs/heads/main/schemas/ad.schema.json
active: true
type: OFFER
title: Online Testanzeige mit Bildern
description: |-
  Erste Zeile.

  Zweite Zeile.
# eigener Kommentar, muss erhalten bleiben
category: 161/225
price: 120
price_type: NEGOTIABLE
repost_count: 0
price_reduction_count: 0
shipping_type: SHIPPING
shipping_costs: 0.49
shipping_options: []
images:
  - bilder/a.jpg
id: 3000000001
created_on: '2026-08-17T00:00:00+02:00'
updated_on:
content_hash: 70354ddedb3215595a7cfd08c9d72d33f4116a1207fb73961ec0ad942f7a970e
"""

DRAFT_AD = """\
# yaml-language-server: $schema=https://raw.githubusercontent.com/Second-Hand-Friends/kleinanzeigen-bot/main/schemas/ad.schema.json
active: false
type: OFFER
title: Entwurf einer Testanzeige
description: |-
  Beschreibung.
category: 161/225
price: 50
shipping_type: SHIPPING
shipping_options:
  - DHL_2
images:
  - bilder/b.jpg
"""

JPG = b"\xff\xd8\xff\xe0fake-jpeg"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "projekt"
    (root / "anzeigen" / "online-ad" / "bilder").mkdir(parents=True)
    (root / "anzeigen" / "entwurf" / "bilder").mkdir(parents=True)
    (root / "vorlagen").mkdir()
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (root / "vorlagen" / "beschreibung-suffix.txt").write_text("Privatverkauf, keine Garantie.\n", encoding="utf-8")
    (root / "anzeigen" / "online-ad" / "ad_online-ad.yaml").write_text(ONLINE_AD, encoding="utf-8")
    (root / "anzeigen" / "online-ad" / "bilder" / "a.jpg").write_bytes(JPG)
    (root / "anzeigen" / "entwurf" / "ad_entwurf.yaml").write_text(DRAFT_AD, encoding="utf-8")
    (root / "anzeigen" / "entwurf" / "bilder" / "b.jpg").write_bytes(JPG)
    return root


@pytest.fixture
def record_file(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "bot-calls.jsonl"
    monkeypatch.setenv("FAKE_BOT_RECORD", str(path))
    monkeypatch.delenv(ENV_USER, raising=False)
    monkeypatch.delenv(ENV_PASS, raising=False)
    return path


def read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture
def runner(project: Path, record_file: Path) -> Runner:
    return Runner(
        root=project,
        bot_cmd=[sys.executable, str(FAKE_BOT)],
        console_mode=False,
        timeout_s=60,
        credentials=lambda: {ENV_USER: TEST_USER, ENV_PASS: TEST_PASS},
    )
