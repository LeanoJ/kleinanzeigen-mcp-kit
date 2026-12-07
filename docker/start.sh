#!/usr/bin/env bash
# Wird von /opt/run-mcp.sh (Start-Skript des Bot-Images) nach Rechteabgabe und Desktop-Start aufgerufen.
set -euo pipefail

mkdir -p "$KA_STATE_DIR" "$(dirname "$KA_CREDENTIALS_FILE")" "$(dirname "$KA_AUTH_FILE")"
chmod 700 "$(dirname "$KA_CREDENTIALS_FILE")" "$(dirname "$KA_AUTH_FILE")" 2>/dev/null || true

if [ ! -f "$KA_ROOT/config.yaml" ]; then
   echo "Datenverzeichnis $KA_ROOT ist leer - lege Vorlage an."
   /opt/ka-mcp/.venv/bin/python /opt/ka-mcp/ka_setup.py init
fi
git config --global --add safe.directory "$KA_ROOT" 2>/dev/null || true

if [ -z "${KA_PUBLIC_URL:-}" ]; then
   echo "FEHLER: KA_PUBLIC_URL ist nicht gesetzt (z. B. https://kleinanzeigen.deine-domain.de)." >&2
   exit 1
fi

shown=0
while [ ! -f "$KA_AUTH_FILE" ]; do
   if [ $shown = 0 ]; then
      echo "################################################################"
      echo " Login noch nicht eingerichtet."
      echo " Unraid: Container-Icon -> Console ->  ka-setup auth"
      echo " (danach startet der Server automatisch)"
      echo "################################################################"
      shown=1
   fi
   sleep 5
done
[ -f "$KA_CREDENTIALS_FILE" ] || echo "WARNUNG: Bot-Zugangsdaten fehlen - in der Konsole: ka-setup credentials"

cd "$KA_ROOT"
echo "MCP-Server: ${KA_PUBLIC_URL}/mcp (lokal :${KA_PORT})"
exec /opt/ka-mcp/.venv/bin/python /opt/ka-mcp/server.py
