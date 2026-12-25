<img align="right" width="104" height="104" src="docker/unraid/kleinanzeigen-mcp.png" alt="Kleinanzeigen MCP">

# kleinanzeigen-mcp

Manage your [kleinanzeigen.de](https://www.kleinanzeigen.de) listings by chatting with **Claude** – on your phone,
in the browser or in Claude Code. You send photos, Claude identifies the item, researches prices, writes the listing
and shows you a short approval summary. Your "OK" publishes it.

Under the hood this is an MCP server (Model Context Protocol) around the open-source
[kleinanzeigen-bot](https://github.com/Second-Hand-Friends/kleinanzeigen-bot), packaged as a single container
with Chromium and a web desktop. It runs on your own server (Unraid, any Docker host) with **your home IP**.

> 🇩🇪 **Deutsche Anleitung weiter unten:** [Zur deutschen Version](#deutsch)

> ⚠️ Using a bot may violate the kleinanzeigen.de terms of service. Use it moderately and at your own risk.
> The server limits publishing to 3 ads per day by default and never runs bulk actions.

---

## Contents

1. [How it works](#how-it-works)
2. [Requirements](#requirements)
3. [Get the image](#1-get-the-image)
4. [Install – Unraid](#2a-install--unraid)
5. [Install – Docker Compose](#2b-install--docker-compose)
6. [First-time setup](#3-first-time-setup)
7. [Make it reachable](#4-make-it-reachable) (reverse proxy · Tailscale Funnel · tailnet only)
8. [Connect Claude](#5-connect-claude)
9. [Bot login & import your ads](#6-bot-login--import-existing-ads)
10. [Daily use](#daily-use)
11. [Security](#security)
12. [Updates](#updates) · [Troubleshooting](#troubleshooting)

## How it works

```
Claude (app / web / Claude Code)
   │  HTTPS + OAuth (password + TOTP)
   ▼
Reverse proxy or Tailscale Funnel ──►  container "kleinanzeigen-mcp"
                                         ├─ MCP server :8080  (tools, guard rails, jobs, uploads, auto-commit)
                                         ├─ kleinanzeigen-bot + Chromium (your home IP)
                                         └─ web desktop :6080 (KasmVNC) – only for captcha / SMS / login
```

- **Photos:** Claude gives you an upload link (valid 30 min); pick photos on your phone. GPS/EXIF data is removed.
- **Price research:** web search plus comparable offers on kleinanzeigen.de (`market_prices`).
- **Approval:** new ads are drafts; nothing goes online without your explicit OK. Publish/update/delete are
  marked as destructive so Claude asks first.
- **Jobs:** bot actions run in the background. If the bot needs you (captcha, SMS code), Claude tells you,
  you solve it in the web desktop and say "continue".
- **History:** all ads live in a git repository inside the data folder; every change is committed automatically.

## Requirements

- A Docker host that is always on (Unraid 6.12+/7.x, Synology, Proxmox VM, any Linux) – **x86_64 or arm64**.
  Use a machine at home: kleinanzeigen.de is suspicious of datacenter IPs.
- A kleinanzeigen.de account.
- A Claude plan that supports custom connectors (Pro, Max, Team or Enterprise) – or Claude Code.
- One way to reach the server: your own domain + reverse proxy, **or** Tailscale.
- An authenticator app (Aegis, 2FAS, Google/Microsoft Authenticator, Bitwarden …).

## 1. Get the image

Fork or copy this repository to your own GitHub account (it can stay **private**). The included GitHub Actions
workflow (`.github/workflows/image.yml`) runs the tests and publishes the image (named after the repository) to
`ghcr.io/<your-github-user>/kleinanzeigen-mcp-kit:latest` – on every push and every Monday (new bot releases are
picked up automatically). Run it once manually: *Actions → image → Run workflow*.

Pulling a private image needs a login once on your server (GitHub → Settings → Developer settings →
Personal access tokens (classic) → scope **read:packages** only):

```bash
docker login ghcr.io -u <your-github-user>
```

On **Unraid** `/root` lives in RAM – persist the login:

```bash
cp /root/.docker/config.json /boot/config/ghcr-docker-config.json
echo 'mkdir -p /root/.docker && cp /boot/config/ghcr-docker-config.json /root/.docker/config.json' >> /boot/config/go
```

*Alternative:* build locally with `docker compose up -d --build` (no registry needed).

## 2a. Install – Unraid

1. Edit `docker/unraid/kleinanzeigen-mcp.xml`: replace `YOUR_GITHUB_USER`. Copy it to
   `/boot/config/plugins/dockerMan/templates-user/my-kleinanzeigen-mcp.xml`.
2. *Docker → Add Container → Template:* `kleinanzeigen-mcp`.
3. Fill in:

| Field | Example |
|---|---|
| Public URL (`KA_PUBLIC_URL`) | `https://kleinanzeigen.example.com` (see [step 4](#4-make-it-reachable)) |
| Desktop URL (`KA_DESKTOP_URL`) | `http://<server-lan-ip>:16080` (LAN only is fine) |
| Cookie domain (`KA_COOKIE_DOMAIN`) | empty – only needed if the desktop is published via reverse proxy |
| VNC password | your own, ≥ 6 characters |
| Ports | 18080 → MCP, 16080 → desktop (change if taken) – **never forward on the router** |
| Data | `/mnt/user/appdata/kleinanzeigen-mcp` |

4. *Apply*, then enable **Autostart** for the container.

## 2b. Install – Docker Compose

```bash
git clone https://github.com/<your-github-user>/kleinanzeigen-mcp-kit.git && cd kleinanzeigen-mcp-kit
cp .env.example .env      # set KA_IMAGE, KA_PUBLIC_URL, VNC_PASSWORD …
docker compose up -d      # or: docker compose up -d --build
docker compose logs -f
```

Ports are bound to `127.0.0.1` – a reverse proxy or Tailscale on the same host is expected in front.

## 3. First-time setup

The container log first says *"Login noch nicht eingerichtet"* – that's expected. Open a console
(Unraid: container icon → *Console*; Compose: `docker compose exec kleinanzeigen-mcp bash`):

```bash
ka-setup auth          # login for Claude: password (≥12 chars) + QR code for your authenticator app
ka-setup credentials   # kleinanzeigen.de e-mail + password for the bot (stored with mode 600)
ka-setup status        # check – "Browserprofil: FEHLT" is normal until the first bot login
```

The server starts automatically a few seconds after `ka-setup auth`.

**Contact data for new ads** (name, postcode, city) goes into `config.yaml` → `ad_defaults.contact` in the data
folder. Edit it as the owner of the data folder (not as root):

```bash
OWNER=$(stat -c %u:%g <data-folder>/kleinanzeigen)
docker exec -u "$OWNER" kleinanzeigen-mcp sed -i "s/^    name: ''\$/    name: Firstname L./; s/^    zipcode: ''\$/    zipcode: '12345'/; s/^    location: ''\$/    location: State - City/" /mnt/data/kleinanzeigen/config.yaml
```

## 4. Make it reachable

The Claude app and claude.ai call connectors **from Anthropic's cloud**, so for the app the MCP URL must be
reachable publicly over HTTPS. Pick one:

### Option A – own domain + reverse proxy (Nginx Proxy Manager, Traefik, Caddy, SWAG …)

Proxy host `kleinanzeigen.example.com` → `http://<docker-host>:18080`, TLS via Let's Encrypt, and **disable
buffering** (Claude streams responses). Nginx Proxy Manager → *Advanced*:

```nginx
proxy_buffering off;
proxy_cache off;
proxy_read_timeout 300s;
proxy_send_timeout 300s;
client_max_body_size 200m;
```

Split DNS / internal DNS: create the same proxy host on your internal proxy too, otherwise the login page and
upload links fail at home. If other internal services share the same proxy, protect them with an access list –
publishing port 443 makes all proxy hosts reachable.

The web desktop does **not** have to be public. If you want it anyway, see `docs/UNRAID.md` (forward-auth
example: only reachable after the same password + TOTP login).

### Option B – Tailscale Funnel (no domain, no port forwarding)

Funnel publishes exactly one service on `https://<machine>.<tailnet>.ts.net` – nothing else of your network.
Enable Funnel for the node in your tailnet policy, then on the Docker host:

```bash
tailscale funnel --bg 18080
tailscale funnel status          # shows the public https URL
```

If port 443 of the node is already used by another funnel, use one of the other two Funnel ports:
`tailscale funnel --bg --https=10000 http://127.0.0.1:18080` – the public URL then ends in `:10000`.

Set `KA_PUBLIC_URL` to that URL (without trailing slash) and recreate the container. On Unraid 7 you can also use
the container's built-in *Use Tailscale* option with Funnel enabled.
The web desktop stays private: open `http://<docker-host>:16080` via the tailnet (`tailscale serve`) or LAN.

### Option C – tailnet only (Claude Code, no Claude app)

Without Funnel the server is only reachable inside your tailnet, e.g. `tailscale serve --bg 18080` →
`https://<machine>.<tailnet>.ts.net`. That works for **Claude Code** on a device in your tailnet, but **not**
for the Claude app / claude.ai (Anthropic's cloud cannot reach your tailnet).

### Check

`https://<your-url>/healthz` → `ok`, `https://<your-url>/mcp` without login → `401`.

## 5. Connect Claude

**Claude app / claude.ai:** *Settings → Connectors → Add custom connector*

- Name `Kleinanzeigen`, URL `https://<your-url>/mcp`
- Authentication *"Sign in now"*, OAuth client *"Register automatically"* (defaults), no headers
- *Connect* → your server's login page → **password from `ka-setup auth`** + 6-digit code. Each code works once;
  after 5 failed attempts the login is locked for 15 minutes (restarting the container clears it).
- In the connector settings set `publish_ad`, `update_ad`, `delete_ad`, `extend_ads`, `reserve_ad`, `activate_ad`
  to **"Always ask"**.
- Optional: create a Claude project "Kleinanzeigen" and paste `docs/claude-projekt.md` (German) as instructions.

The connector is then available in the mobile app as well.

**Claude Code:** add the same URL as an HTTP MCP server, e.g.
`claude mcp add --transport http kleinanzeigen https://<your-url>/mcp`, and sign in when prompted.

## 6. Bot login & import existing ads

The bot uses its own Chromium profile inside the container. The first login from a new "device" often needs an
SMS or e-mail confirmation:

1. Open the web desktop (`http://<docker-host>:16080`, user `user`, VNC password).
2. In Claude: *"Download all my ads"* (`download_ads`). The bot signs in, imports all online ads and commits them.
3. If Claude reports *"wartet_auf_dich"* (waiting for you): finish the login/captcha in the desktop and say
   *"continue"*.

## Daily use

- *"I'm selling my old router."* → upload link → photos → Claude researches and shows the approval summary →
  *"OK"* (or *"OK, but 25 €"*) → published, link returned.
- *"Price to 25 €"*, *"it's reserved"*, *"available again"*, *"sold"*, *"extend what expires soon"*,
  *"what's online?"*
- Extending is preferred over re-publishing (keeps watchers, doesn't count towards the monthly quota; only
  possible within 8 days before expiry).

### Tools

| Tool | Purpose | Goes online? |
|---|---|---|
| `list_ads`, `get_ad`, `bot_status`, `bot_version` | overview, details, online status/expiry | no |
| `upload_link`, `list_inbox`, `view_photos`, `take_photos`, `restore_photos` | photo upload, viewing, adding (strips GPS), undoing the optional enhancement | no |
| `market_prices` | comparable offers on kleinanzeigen.de | no (read only) |
| `save_ad`, `verify_ads` | create/edit drafts, validate | no |
| `publish_ad`, `update_ad`, `extend_ads`, `reserve_ad`, `activate_ad`, `delete_ad` | change listings | **yes** |
| `download_ads`, `bot_login`, `job_status`, `bot_continue` | import, login, background jobs | no |
| `sync_expired`, `list_expired`, `restore_ad` *(only with `KA_KEEP_EXPIRED=1`)* | keep expired ads, bring them back as drafts | no |

### Inbox and replies

The default `KA_MESSAGES=demo` uses sample conversations and cannot send messages. To use your own inbox,
set `KA_MESSAGES=live` in Unraid or in the Compose `.env` file, recreate the container and make sure the bot is
signed in. For local use, set the variable before starting the server. Chromium needs a persistent
`browser.user_data_dir` and `use_private_window: false`. It shares the bot's profile and lock.

1. `list_conversations` shows up to 50 recent conversations. Use `nur_ungelesene=true` to filter that list.
   Check `testdaten` and open one thread with `get_conversation`.
2. Save a reply with `save_message_draft` using `kind=reply` and the conversation ID.
   Manage drafts with `list_message_drafts`, `get_message_draft`, `update_message_draft` and `delete_message_draft`.
3. `preview_message_draft` returns the recipient, listing, text and approval code. Review each reply before
   authorizing `send_message_draft`. Changes to the text, recipient or thread invalidate the code.
   If delivery is uncertain, check the thread before doing anything else. Never resend automatically.

Only existing threads support replies. A draft with `kind=new` cannot start a conversation.
`KA_MAX_MESSAGES_PER_DAY` defaults to 20. The inbox uses an unofficial interface that may change or violate
the site's terms. Your chat client receives the messages you open. Drafts are stored unencrypted in
`KA_STATE_DIR/message-drafts/` (Docker: `/mnt/data/state/message-drafts/`). Keep this directory and its backups private.

### Optional: keep expired ads (`KA_KEEP_EXPIRED=1`)

Off by default. When switched on, *"check for expired ads"* (`sync_expired`) compares your local ads with your
account. Ads that are no longer listed, or are inactive and past their expiry date, are moved with text, price and
photos to `anzeigen/_abgelaufen/` – nothing is changed online. *"Put the router back online"* (`restore_ad`) turns
such an ad into a normal draft; after your OK `publish_ad` posts it as a new ad (counts towards the daily limit).
Only ads that exist locally can be kept – run `download_ads` once for ads created outside of Claude.

### Optional: gentle photo enhancement (`KA_PHOTO_ENHANCE=1`)

Off by default. When switched on, `take_photos` applies a mild white balance, contrast and sharpening. Nothing is
retouched or cropped, and white balance is skipped when the photo has no bright neutral area to measure. The
unenhanced version stays in `bilder/_original/`; `restore_photos` brings it back. Existing ads are not touched.
`take_photos(enhance=true|false)` overrides the setting for a single call.

## Security

- Single-user OAuth 2.1 (via the MCP SDK): password (PBKDF2) + TOTP, redirects only to `claude.ai`/`claude.com`,
  hashed tokens bound to this server, lockout after 5 failures, TOTP replay protection.
- The bot password is stored in `<data>/secrets/credentials.env` (mode 600) and only passed to the bot process.
- Guard rails: each listing change runs against a temporary config containing only the target ad; no `all`/`due`/`--force`;
  daily publish limit; drafts can't be updated/deleted; uncertain results are never retried automatically.
- Upload links are HMAC-signed and expire after 30 minutes; in server mode photos are only taken from the inbox.
- Ports are not meant to be forwarded directly; KasmVNC has its own password in addition.

## Updates

The workflow rebuilds the image every Monday with the latest bot release. Update the container on Unraid via
*Docker → Check for Updates → apply update*, with Compose via `docker compose pull && docker compose up -d`.
Your data in the data folder is kept.

## Troubleshooting

| Problem | Fix |
|---|---|
| Container log: *"Login noch nicht eingerichtet"* | run `ka-setup auth` |
| `502 Bad Gateway` at home | internal DNS / internal proxy host missing (split DNS) |
| Login page: *"Passwort oder Code falsch"* | use the password from `ka-setup auth`, wait for the next code |
| *"Zu viele Fehlversuche"* | wait 15 min or restart the container |
| Bot needs login / captcha | open the web desktop, solve it, tell Claude "continue" |
| Permission denied when editing files | act as the owner of the data folder (`docker exec -u "$OWNER" …`), not as root |
| Logs | `<data>/kleinanzeigen/logs/` (bot runs, `mcp-server.log`) |

Development: `cd mcp-server && uv run pytest` (≈110 tests, incl. the full OAuth flow). Container tests:
`docker build -f docker/Dockerfile --target test .`

Credits: [kleinanzeigen-bot](https://github.com/Second-Hand-Friends/kleinanzeigen-bot) (AGPL-3.0) – files in
`docker/upstream/` are taken unchanged from it, see `docker/upstream/HERKUNFT.txt`.

---

<a id="deutsch"></a>

# 🇩🇪 Deutsch

Verwalte deine [kleinanzeigen.de](https://www.kleinanzeigen.de)-Anzeigen im Chat mit **Claude** – am Handy, im
Browser oder in Claude Code. Du schickst Fotos, Claude erkennt den Artikel, recherchiert Preise, schreibt die
Anzeige und zeigt dir eine kurze Freigabe-Übersicht. Dein „OK“ veröffentlicht sie.

Technisch ist das ein MCP-Server um den Open-Source-[kleinanzeigen-bot](https://github.com/Second-Hand-Friends/kleinanzeigen-bot),
als ein Container mit Chromium und Web-Desktop. Er läuft auf deinem eigenen Server (Unraid oder jeder Docker-Host)
mit **deiner Heim-IP**.

> ⚠️ Die Nutzung eines Bots kann gegen die Nutzungsbedingungen von kleinanzeigen.de verstoßen. Maßvoll und auf
> eigenes Risiko nutzen. Standardmäßig höchstens 3 Veröffentlichungen pro Tag, nie Sammelaktionen.

## So funktioniert es

```
Claude (App / Web / Claude Code)
   │  HTTPS + OAuth (Passwort + TOTP)
   ▼
Reverse Proxy oder Tailscale Funnel ──►  Container "kleinanzeigen-mcp"
                                           ├─ MCP-Server :8080 (Tools, Leitplanken, Jobs, Upload, Auto-Commit)
                                           ├─ kleinanzeigen-bot + Chromium (deine Heim-IP)
                                           └─ Web-Desktop :6080 (KasmVNC) – nur für Captcha / SMS / Login
```

- **Fotos:** Claude gibt dir einen Upload-Link (30 min gültig), du wählst die Fotos am Handy. GPS/EXIF wird entfernt.
- **Preise:** Websuche plus Vergleichsangebote auf kleinanzeigen.de (`market_prices`).
- **Freigabe:** Neue Anzeigen sind Entwürfe; nichts geht ohne dein ausdrückliches OK online.
- **Jobs:** Bot-Aktionen laufen im Hintergrund. Braucht der Bot dich (Captcha, SMS), sagt Claude Bescheid – du
  erledigst es im Web-Desktop und schreibst „weiter“.
- **Historie:** Alle Anzeigen liegen in einem Git-Repo im Datenordner, jede Änderung wird automatisch committet.

## Voraussetzungen

- Ein dauerhaft laufender Docker-Host (Unraid 6.12+/7.x, Synology, Proxmox-VM, Linux), **x86_64 oder arm64**, bei dir
  zu Hause (Rechenzentrums-IPs sind bei kleinanzeigen.de unbeliebt).
- Ein kleinanzeigen.de-Konto.
- Ein Claude-Abo mit Custom Connectors (Pro, Max, Team, Enterprise) – oder Claude Code.
- Erreichbarkeit: eigene Domain + Reverse Proxy **oder** Tailscale.
- Eine Authenticator-App.

## 1. Image beziehen

Repo in deinen eigenen GitHub-Account forken/kopieren (darf **privat** bleiben). Der GitHub-Actions-Workflow
testet und veröffentlicht das Image (benannt nach dem Repo) nach `ghcr.io/<dein-github-name>/kleinanzeigen-mcp-kit:latest` – bei jedem Push und
jeden Montag (neue Bot-Versionen kommen automatisch). Einmal manuell starten: *Actions → image → Run workflow*.

Für ein privates Image einmal auf dem Server anmelden (Token „classic“ nur mit **read:packages**):

```bash
docker login ghcr.io -u <dein-github-name>
```

Auf **Unraid** liegt `/root` im RAM – Anmeldung dauerhaft machen:

```bash
cp /root/.docker/config.json /boot/config/ghcr-docker-config.json
echo 'mkdir -p /root/.docker && cp /boot/config/ghcr-docker-config.json /root/.docker/config.json' >> /boot/config/go
```

Alternativ lokal bauen: `docker compose up -d --build`.

## 2a. Installation – Unraid

1. In `docker/unraid/kleinanzeigen-mcp.xml` `YOUR_GITHUB_USER` ersetzen, Datei nach
   `/boot/config/plugins/dockerMan/templates-user/my-kleinanzeigen-mcp.xml` kopieren.
2. *Docker → Add Container → Template* `kleinanzeigen-mcp`.
3. Ausfüllen:

| Feld | Beispiel |
|---|---|
| Öffentliche URL (`KA_PUBLIC_URL`) | `https://kleinanzeigen.example.com` (siehe [Schritt 4](#4-erreichbar-machen)) |
| Desktop-URL (`KA_DESKTOP_URL`) | `http://<server-lan-ip>:16080` (nur Heimnetz reicht) |
| Cookie-Domain | leer lassen (nur nötig, wenn der Desktop über den Reverse Proxy veröffentlicht wird) |
| VNC-Passwort | eigenes, mind. 6 Zeichen |
| Ports | 18080 → MCP, 16080 → Desktop – **nie am Router freigeben** |
| Daten | `/mnt/user/appdata/kleinanzeigen-mcp` |

4. *Apply* und beim Container **Autostart** einschalten.

## 2b. Installation – Docker Compose

```bash
git clone https://github.com/<dein-github-name>/kleinanzeigen-mcp-kit.git && cd kleinanzeigen-mcp-kit
cp .env.example .env      # KA_IMAGE, KA_PUBLIC_URL, VNC_PASSWORD … anpassen
docker compose up -d      # oder: docker compose up -d --build
docker compose logs -f
```

Die Ports hängen an `127.0.0.1` – davor gehört ein Reverse Proxy oder Tailscale auf demselben Host.

## 3. Ersteinrichtung

Im Log steht zuerst *„Login noch nicht eingerichtet“* – das ist richtig. Konsole öffnen (Unraid: Container-Icon →
*Console*; Compose: `docker compose exec kleinanzeigen-mcp bash`):

```bash
ka-setup auth          # Login für Claude: Passwort (≥12 Zeichen) + QR-Code für die Authenticator-App
ka-setup credentials   # kleinanzeigen.de-E-Mail + Passwort für den Bot (Datei mit Rechten 600)
ka-setup status        # Kontrolle – „Browserprofil: FEHLT“ ist bis zum ersten Bot-Login normal
```

Wenige Sekunden nach `ka-setup auth` startet der Server von selbst.

**Kontaktdaten für neue Anzeigen** (Name, PLZ, Ort) stehen in `config.yaml` → `ad_defaults.contact` im Datenordner.
Als Besitzer des Datenordners bearbeiten (nicht als root):

```bash
OWNER=$(stat -c %u:%g <datenordner>/kleinanzeigen)
docker exec -u "$OWNER" kleinanzeigen-mcp sed -i "s/^    name: ''\$/    name: Vorname N./; s/^    zipcode: ''\$/    zipcode: '12345'/; s/^    location: ''\$/    location: Bundesland - Ort/" /mnt/data/kleinanzeigen/config.yaml
```

## 4. Erreichbar machen

Die Claude-App und claude.ai rufen Connectoren **aus Anthropics Cloud** auf – für die App muss die MCP-URL also
öffentlich per HTTPS erreichbar sein. Eine Variante wählen:

### Variante A – eigene Domain + Reverse Proxy (Nginx Proxy Manager, Traefik, Caddy, SWAG …)

Proxy-Host `kleinanzeigen.example.com` → `http://<docker-host>:18080`, TLS per Let's Encrypt, **Puffern aus**
(Claude streamt). Nginx Proxy Manager → *Advanced*:

```nginx
proxy_buffering off;
proxy_cache off;
proxy_read_timeout 300s;
proxy_send_timeout 300s;
client_max_body_size 200m;
```

Bei Split-DNS den Proxy-Host auch im internen Proxy anlegen, sonst scheitern Login-Seite und Upload-Links zu Hause.
Hängen am selben Proxy interne Dienste, diese mit einer Access-Liste schützen – Port 443 öffnet alle Proxy-Hosts.

Der Web-Desktop muss **nicht** öffentlich sein. Wer ihn trotzdem veröffentlichen will: `docs/UNRAID.md`
(Forward-Auth-Beispiel, dann nur nach demselben Login mit Passwort + Code erreichbar).

### Variante B – Tailscale Funnel (ohne Domain, ohne Portfreigabe)

Funnel veröffentlicht genau einen Dienst unter `https://<rechner>.<tailnet>.ts.net` – sonst nichts aus deinem Netz.
Funnel in der Tailnet-Policy für den Rechner erlauben, dann auf dem Docker-Host:

```bash
tailscale funnel --bg 18080
tailscale funnel status          # zeigt die öffentliche https-URL
```

Ist Port 443 des Rechners schon durch einen anderen Funnel belegt, einen der beiden anderen Funnel-Ports nehmen:
`tailscale funnel --bg --https=10000 http://127.0.0.1:18080` – die öffentliche URL endet dann auf `:10000`.

`KA_PUBLIC_URL` auf diese URL setzen (ohne Schrägstrich am Ende) und den Container neu erstellen. Unter Unraid 7
geht auch die eingebaute Option *Use Tailscale* am Container mit aktiviertem Funnel.
Der Web-Desktop bleibt privat: `http://<docker-host>:16080` über das Tailnet (`tailscale serve`) oder im LAN.

### Variante C – nur im Tailnet (Claude Code, keine Claude-App)

Ohne Funnel ist der Server nur im Tailnet erreichbar, z. B. `tailscale serve --bg 18080`. Das genügt für
**Claude Code** auf einem Gerät im Tailnet, **nicht** aber für die Claude-App/claude.ai.

### Kontrolle

`https://<deine-url>/healthz` → `ok`, `https://<deine-url>/mcp` ohne Login → `401`.

## 5. Claude verbinden

**Claude-App / claude.ai:** *Einstellungen → Connectors → Benutzerdefinierten Connector hinzufügen*

- Name `Kleinanzeigen`, URL `https://<deine-url>/mcp`
- Authentifizierung „Jetzt anmelden“, OAuth-Client „Automatisch registrieren“ (Voreinstellungen), keine Header
- *Verbinden* → Login-Seite deines Servers → **Passwort aus `ka-setup auth`** + 6-stelliger Code. Jeder Code gilt nur
  einmal; nach 5 Fehlversuchen ist der Login 15 Minuten gesperrt (Container-Neustart hebt das auf).
- In den Connector-Einstellungen `publish_ad`, `update_ad`, `delete_ad`, `extend_ads`, `reserve_ad`, `activate_ad`
  auf **„Immer nachfragen“** stellen.
- Optional: Claude-Projekt „Kleinanzeigen“ anlegen, `docs/claude-projekt.md` als Projektanweisung einfügen.

Der Connector steht danach auch in der Handy-App zur Verfügung.

**Claude Code:** dieselbe URL als HTTP-MCP-Server hinzufügen, z. B.
`claude mcp add --transport http kleinanzeigen https://<deine-url>/mcp`, und bei der Abfrage anmelden.

## 6. Bot-Login und vorhandene Anzeigen übernehmen

Der Bot nutzt ein eigenes Chromium-Profil im Container. Beim ersten Login von einem neuen „Gerät“ kommt oft eine
SMS- oder E-Mail-Bestätigung:

1. Web-Desktop öffnen (`http://<docker-host>:16080`, Benutzer `user`, VNC-Passwort).
2. In Claude: *„Lade alle meine Anzeigen herunter“* (`download_ads`). Der Bot meldet sich an, importiert alle
   Online-Anzeigen und committet sie.
3. Meldet Claude *„wartet_auf_dich“*: Login/Captcha im Desktop erledigen und „weiter“ schreiben.

## Alltag

- *„Ich verkaufe meinen alten Router.“* → Upload-Link → Fotos → Claude recherchiert und zeigt die Freigabe-Übersicht
  → *„OK“* (oder *„OK, aber 25 €“*) → online, Link kommt zurück.
- *„Preis auf 25 €“*, *„ist reserviert“*, *„wieder frei“*, *„verkauft“*, *„verlänger was bald abläuft“*,
  *„was ist online?“*
- Verlängern statt neu einstellen (behält Merker, zählt nicht ins Kontingent; nur ≤ 8 Tage vor Ablauf).

<a id="postfach"></a>

### Postfach und Antworten

Mit `KA_MESSAGES=demo` (Standard) siehst du nur Testdaten. Ein Versand ist ausgeschlossen.
Für dein eigenes Postfach setze `KA_MESSAGES=live` in Unraid oder in der Compose-Datei `.env`, erstelle den Container
neu und prüfe den Bot-Login. Lokal setzt du die Variable vor dem Serverstart. Chromium verwendet das angemeldete
Bot-Profil (`browser.user_data_dir` gesetzt, `use_private_window: false`) und dieselbe Sperre wie der Bot.

1. `list_conversations` zeigt bis zu 50 aktuelle Unterhaltungen. Mit `nur_ungelesene=true` filterst du diese Liste.
   Prüfe `testdaten` und öffne einen Verlauf mit `get_conversation`.
2. Speichere die Antwort mit `save_message_draft`, `kind=reply` und der Unterhaltungs-ID. Verwalte Entwürfe mit
   `list_message_drafts`, `get_message_draft`, `update_message_draft` und `delete_message_draft`.
3. `preview_message_draft` zeigt Empfänger, Anzeige, Text und Freigabe-Code. Prüfe jede Antwort einzeln vor
   der Freigabe für `send_message_draft`. Bei Änderungen an Text, Empfänger oder Verlauf verfällt der Code.
   Ist das Ergebnis unklar, prüfe den Verlauf. Niemals automatisch erneut senden.

Nur bestehende Unterhaltungen lassen sich beantworten. Mit `kind=new` kannst du lediglich einen Entwurf erstellen.
`KA_MAX_MESSAGES_PER_DAY` begrenzt die Antworten auf standardmäßig 20 pro Tag. Der Zugriff erfolgt über eine
inoffizielle Schnittstelle, die sich ändern kann. Die Nutzung kann gegen die Nutzungsbedingungen verstoßen.
Gelesene Nachrichten gehen an deinen Chat-Client. Entwürfe liegen unverschlüsselt unter
`KA_STATE_DIR/message-drafts/` (Docker: `/mnt/data/state/message-drafts/`). Schütze auch die Sicherungen.

### Optional: abgelaufene Anzeigen aufbewahren (`KA_KEEP_EXPIRED=1`)

Standardmäßig aus; in der Unraid-Vorlage das Feld *Abgelaufene Anzeigen aufbewahren* auf `1` stellen. Dann gibt es
drei zusätzliche Tools:

- *„Prüf, ob Anzeigen abgelaufen sind“* (`sync_expired`): gleicht die lokalen Anzeigen mit deinem Konto ab. Was dort
  nicht mehr steht oder inaktiv und über dem Ablaufdatum ist, wandert mit Text, Preis und Fotos nach
  `anzeigen/_abgelaufen/`. Online wird dabei nichts geändert.
- *„Welche Anzeigen sind abgelaufen?“* (`list_expired`).
- *„Stell den Router wieder ein“* (`restore_ad`): macht daraus einen normalen Entwurf; nach deinem OK stellt
  `publish_ad` ihn als neue Anzeige ein (zählt ins Tageslimit).

Aufbewahrt wird nur, was lokal vorhanden ist – Anzeigen, die du außerhalb von Claude erstellt hast, einmal mit
`download_ads` übernehmen.

### Optional: Fotos leicht verbessern (`KA_PHOTO_ENHANCE=1`)

Standardmäßig aus. Eingeschaltet passt `take_photos` Weißabgleich, Kontrast und Schärfe leicht an. Es wird nichts
retuschiert oder zugeschnitten; ohne helle, neutrale Fläche im Bild entfällt der Weißabgleich. Die unverbesserte
Fassung bleibt in `bilder/_original/`, *„Nimm die Originalfotos“* (`restore_photos`) holt sie zurück. Bestehende
Anzeigen bleiben unberührt.

Die Tool-Übersicht steht im englischen Teil oben.

## Sicherheit

- Ein-Nutzer-OAuth 2.1 (über das MCP-SDK): Passwort (PBKDF2) + TOTP, Weiterleitungen nur zu `claude.ai`/`claude.com`,
  Tokens gehasht und an diesen Server gebunden, Sperre nach 5 Fehlversuchen, Schutz gegen Code-Wiederverwendung.
- Das Bot-Passwort liegt in `<daten>/secrets/credentials.env` (Rechte 600) und geht nur an den Bot-Prozess.
- Leitplanken: Jede Anzeigenänderung läuft gegen eine temporäre Config mit nur der Zielanzeige; kein
  `all`/`due`/`--force`; Tageslimit; Entwürfe lassen sich nicht aktualisieren/löschen; unsichere Ergebnisse werden
  nie automatisch wiederholt.
- Upload-Links sind HMAC-signiert und 30 Minuten gültig; im Server-Betrieb werden Fotos nur aus dem Eingang übernommen.
- Ports nie direkt freigeben; KasmVNC hat zusätzlich ein eigenes Passwort.

## Updates

Der Workflow baut das Image jeden Montag mit dem neuesten Bot-Release neu. Unraid: *Docker → Check for Updates →
apply update*; Compose: `docker compose pull && docker compose up -d`. Deine Daten bleiben erhalten.

## Fehlersuche

| Problem | Lösung |
|---|---|
| Log: *„Login noch nicht eingerichtet“* | `ka-setup auth` ausführen |
| `502 Bad Gateway` zu Hause | interner DNS-Eintrag / interner Proxy-Host fehlt (Split-DNS) |
| Login-Seite: *„Passwort oder Code falsch“* | Passwort aus `ka-setup auth` nehmen, auf den nächsten Code warten |
| *„Zu viele Fehlversuche“* | 15 min warten oder Container neu starten |
| Bot braucht Login / Captcha | Web-Desktop öffnen, erledigen, Claude „weiter“ schreiben |
| *Permission denied* beim Bearbeiten | als Besitzer des Datenordners arbeiten (`docker exec -u "$OWNER" …`), nicht als root |
| Logs | `<daten>/kleinanzeigen/logs/` (Bot-Läufe, `mcp-server.log`) |

Ausführlichere Unraid-Anleitung (Deutsch): `docs/UNRAID.md`.
