# Kleinanzeigen-MCP auf Unraid

Ziel: Claude (Handy-App oder claude.ai, in jedem Chat/Projekt) erreicht deinen Kleinanzeigen-Server über eine URL.
Dein PC muss dafür nicht laufen.

```
Claude (App/Web)  ──HTTPS──►  Reverse Proxy  ──►  Container kleinanzeigen-mcp (Unraid)
  Custom Connector              kleinanzeigen.<domain>   :8080  MCP-Server (OAuth: Passwort + TOTP)
                                ka-desktop.<domain>         :6080  Web-Desktop (Captcha/SMS/Login), Forward-Auth
                                                                kleinanzeigen-bot + Chromium (Heim-IP)
```

## 1. Image beziehen

Das Image baut GitHub Actions aus dem privaten Repo und legt es privat unter
`ghcr.io/<github-user>/<repo-name>:latest` ab (montags automatisch neu, inkl. neuer Bot-Version).
Es baut die Laufzeit (Debian, Chromium, KasmVNC) nach dem Vorbild des offiziellen Bot-Images selbst und lädt die
offizielle Bot-Binary aus dem GitHub-Release (SHA256-geprüft) – unabhängig vom veröffentlichten Bot-Image,
dessen amd64-Variante auf ghcr.io zeitweise defekt war.

Unraid muss einmal bei ghcr.io angemeldet werden (Token mit Recht **read:packages**,
GitHub → Settings → Developer settings → Personal access tokens):

```bash
docker login ghcr.io -u <github-user>
```

## 2. Container anlegen

1. `docker/unraid/kleinanzeigen-mcp.xml` nach `/boot/config/plugins/dockerMan/templates-user/` kopieren
   (`YOUR_GITHUB_USER` darin durch deinen GitHub-Benutzer ersetzen).
2. Unraid → Docker → **Add Container** → Template `kleinanzeigen-mcp` wählen und ausfüllen:

| Feld | Beispiel |
|---|---|
| Öffentliche URL (`KA_PUBLIC_URL`) | `https://kleinanzeigen.deine-domain.de` |
| Desktop-URL (`KA_DESKTOP_URL`) | `https://ka-desktop.deine-domain.de` |
| Cookie-Domain (`KA_COOKIE_DOMAIN`) | `.deine-domain.de` |
| Daten | `/mnt/user/appdata/kleinanzeigen-mcp` |
| Ports (Host) | 18080 → MCP, 16080 → Desktop – **nicht** am Router freigeben |
| Abgelaufene Anzeigen aufbewahren (`KA_KEEP_EXPIRED`) | `0` = aus (Standard), `1` = abgelaufene Anzeigen sichern und wieder einstellbar machen |
| Fotos leicht verbessern (`KA_PHOTO_ENHANCE`) | `0` = aus (Standard), `1` = Fotos beim Übernehmen leicht verbessern, Originale bleiben erhalten |
| Nachrichten (`KA_MESSAGES`) | `demo` (Standard) für Testdaten oder `live` für das angemeldete Postfach |
| Max. Antworten pro Tag (`KA_MAX_MESSAGES_PER_DAY`) | `20` (Standard) |

**Wechsel von einem anderen Image:** Alten Container stoppen und das gesamte Datenverzeichnis sichern.
Im bestehenden Container das Repository auf `ghcr.io/leanoj/kleinanzeigen-mcp-kit:latest` ändern,
die Zuordnung zu `/mnt/data`, URLs und Ports beibehalten. Die beiden Variablen bei Bedarf von Hand ergänzen.
Vor dem Aktivieren die [Hinweise zum Postfach](../README.md#postfach) lesen. Nach dem Start mit
`list_conversations` prüfen, ob `testdaten` zum gewählten Modus passt. Dafür ist kein Versand nötig.
Nie zwei Container mit demselben Browserprofil gleichzeitig starten.

`--shm-size=1g` steht schon in den Extra-Parametern (Chromium braucht Shared Memory).

## 3. Ersteinrichtung (Container-Konsole)

Unraid → Docker → Container-Icon → **Console**:

```bash
ka-setup auth          # Login für Claude: Passwort + QR-Code für die Authenticator-App
ka-setup credentials   # kleinanzeigen.de-Zugangsdaten für den Bot (Datei, Rechte 600)
ka-setup status        # Kontrolle
```

Der Server wartet beim ersten Start, bis `ka-setup auth` erledigt ist, und startet dann von selbst.

## 4. Anzeigen übernehmen und Kontaktdaten eintragen

Das Datenverzeichnis ist `/mnt/user/appdata/kleinanzeigen-mcp/kleinanzeigen` (Git-Repo mit `anzeigen/`, `config.yaml`,
`vorlagen/`). Beim ersten Start wird dort eine leere Vorlage angelegt.

**Anzeigen:** Web-Desktop öffnen und in Claude „Lade alle meine Anzeigen herunter“ (Tool `download_ads`). Der Bot
meldet sich an (bei einem neuen Gerät ggf. SMS/E-Mail-Bestätigung im Web-Desktop, dann „weiter“) und importiert alle
Online-Anzeigen. Das Browserprofil eines PCs lässt sich nicht übertragen (Chrome verschlüsselt Cookies gerätegebunden).

**Hinweis Versand:** Zeigt kleinanzeigen.de „Versand ab 0,49 €“ (Aktionspreis), erkennt der Download die
Versandoptionen nicht und speichert `shipping_costs`. Vor dem nächsten `update_ad` die Optionen wieder setzen
(`save_ad` mit `shipping_costs: null` und z. B. `shipping_options: [DHL_2, Hermes_Päckchen]`) – der Server meldet das
als Blocker.

**Kontaktdaten** (für neue Anzeigen) in `config.yaml` unter `ad_defaults.contact` – im Unraid-Terminal als Besitzer
des Datenordners (auf Unraid meist `99:100`, nicht root, sonst kann der Container die Datei nicht mehr schreiben):

```bash
OWNER=$(stat -c %u:%g /mnt/user/appdata/kleinanzeigen-mcp/kleinanzeigen)
docker exec -u "$OWNER" kleinanzeigen-mcp sed -i "s/^    name: ''\$/    name: Vorname N./; s/^    zipcode: ''\$/    zipcode: '12345'/; s/^    location: ''\$/    location: Bundesland - Ort/" /mnt/data/kleinanzeigen/config.yaml
docker exec -u "$OWNER" -e HOME=/tmp/home kleinanzeigen-mcp git -C /mnt/data/kleinanzeigen -c user.name=kleinanzeigen-mcp -c user.email=kleinanzeigen-mcp@localhost commit -q -am "config: Kontaktdaten"
```

## 5. Reverse Proxy

### MCP-Server: `kleinanzeigen.<domain>` → `http://<unraid-ip>:18080`

Wichtig: Antworten dürfen nicht gepuffert werden (Streaming), Timeouts großzügig.

**Nginx Proxy Manager** – Proxy Host, SSL mit Let's Encrypt, *Advanced*:
```nginx
proxy_buffering off;
proxy_cache off;
proxy_read_timeout 300s;
proxy_set_header Connection "";
proxy_http_version 1.1;
```

### Web-Desktop: `ka-desktop.<domain>` → `http://<unraid-ip>:16080` mit Login

Websockets einschalten. Zugriff nur nach Login am MCP-Server (gleiches Passwort + TOTP, Cookie für 12 h).
Zusätzlich fragt KasmVNC sein eigenes Passwort ab (Benutzer `user`, Passwort aus `VNC_PASSWORD` bzw.
`/mnt/data/.vnc-password`).

**Nginx Proxy Manager** – Proxy Host mit *Websockets Support*, *Advanced*:
```nginx
auth_request /__ka_auth;
error_page 401 = @ka_login;

location = /__ka_auth {
    internal;
    proxy_pass http://<unraid-ip>:18080/auth/forward;
    proxy_pass_request_body off;
    proxy_set_header Content-Length "";
    proxy_set_header Cookie $http_cookie;
}
location @ka_login {
    return 302 https://kleinanzeigen.<domain>/login?next=https://$host$request_uri;
}
```

**Traefik** (Labels/dynamic config):
```yaml
http:
  middlewares:
    ka-auth:
      forwardAuth:
        address: "http://<unraid-ip>:18080/auth/forward?redirect=1"
```

**Caddy**:
```caddy
ka-desktop.<domain> {
    forward_auth <unraid-ip>:18080 {
        uri /auth/forward?redirect=1
    }
    reverse_proxy <unraid-ip>:16080
}
```

## 6. In Claude verbinden

1. claude.ai → **Einstellungen → Connectors → Custom Connector hinzufügen**
   - Name: `Kleinanzeigen`, URL: `https://kleinanzeigen.<domain>/mcp`
   - Authentifizierung „Jetzt anmelden“, OAuth-Client „Automatisch registrieren“ (Voreinstellungen), keine Header.
2. **Verbinden** → Login-Seite deines Servers → **Login-Passwort aus `ka-setup auth`** (nicht das
   kleinanzeigen.de- oder VNC-Passwort) + 6-stelliger Code → fertig. Jeder Code gilt nur einmal; nach 5 Fehlversuchen
   ist der Login 15 Minuten gesperrt (ein Container-Neustart hebt die Sperre auf).
   Der Connector steht danach auch in der Handy-App zur Verfügung.
3. In den Connector-Einstellungen die Tools `publish_ad`, `update_ad`, `delete_ad`, `extend_ads`,
   `reserve_ad`, `activate_ad` auf **„Immer nachfragen“** stellen.
4. Optional ein Claude-Projekt „Kleinanzeigen“ anlegen und `docs/claude-projekt.md` als Projektanweisung einfügen.

## Alltag

- „Ich verkaufe meinen Router“ → Claude schickt einen **Upload-Link** → Fotos auswählen → Claude recherchiert und
  zeigt die Freigabe-Übersicht → „OK“ → Anzeige ist online.
- Braucht der Bot dich (Captcha/SMS): Claude sagt Bescheid, du öffnest `https://ka-desktop.<domain>`, erledigst es
  und schreibst „weiter“.
- Jede Änderung wird im Datenverzeichnis automatisch per Git committet.

## Fehlersuche

- Logs: `/mnt/user/appdata/kleinanzeigen-mcp/kleinanzeigen/logs/` (Bot-Läufe, `mcp-server.log`)
- Container-Log zeigt Start, URL und Hinweise.
- Login vergessen/neues Handy: `ka-setup auth` erneut (alte Anmeldungen werden ungültig, Connector neu verbinden).
- Hängender Bot: Container neu starten (laufende Jobs werden dabei abgebrochen).
