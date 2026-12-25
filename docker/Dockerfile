# syntax=docker/dockerfile:1
# Kleinanzeigen-MCP: Laufzeit wie das offizielle kleinanzeigen-bot-Image (Debian, Chromium, KasmVNC-Web-Desktop),
# offizielle Bot-Release-Binary (SHA256-geprüft) + MCP-Server (HTTP, Login).
# Build-Kontext ist die Repo-Wurzel:  docker build -f docker/Dockerfile --target app -t kleinanzeigen-mcp .
#
# Die Laufzeit-Stufe folgt docker/image/Dockerfile von github.com/Second-Hand-Friends/kleinanzeigen-bot
# (AGPL-3.0-or-later, © Sebastian Thomschke and contributors); Hilfsdateien in docker/upstream/.

FROM debian:trixie-slim AS app

ARG DEBIAN_FRONTEND=noninteractive
ARG LC_ALL=C
ARG TARGETARCH
ARG LOCALES="de_DE.UTF-8 en_US.UTF-8"
ARG DEFAULT_LANG=de_DE.UTF-8
ARG USER_UID=1000
ARG KASMVNC_URL_AMD64=https://github.com/kasmtech/KasmVNC/releases/download/v1.5.2/kasmvncserver_debian_trixie_1.5.2_amd64.deb
ARG KASMVNC_SHA256_AMD64=6ed957163275088a5ce52b525f82f145014e3289699d576ce26745a4249407f8
ARG KASMVNC_URL_ARM64=https://github.com/kasmtech/KasmVNC/releases/download/v1.5.2/kasmvncserver_debian_trixie_1.5.2_arm64.deb
ARG KASMVNC_SHA256_ARM64=904615b506c517242f3da3ff2eacd349013fc8cdb2dc205e5e4dad4ec6f62fa9
# GitHub-Release-Tag des Bots ("latest" = aktuelles Release; wöchentlicher CI-Neubau übernimmt Updates)
ARG BOT_RELEASE=latest

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

RUN <<EOF
  apt-get update
  apt-get install --no-install-recommends -y ca-certificates curl
  update-ca-certificates
  apt-get install --no-install-recommends -y \
    chromium chromium-l10n chromium-sandbox \
    fonts-dejavu-core fonts-liberation fonts-noto-core fonts-noto-color-emoji fonts-noto-mono \
    libegl1 libgl1-mesa-dri libglx-mesa0 \
    locales openbox tzdata ssl-cert x11-utils \
    git python3 python3-venv tini
  for locale in $LOCALES; do sed -i "s/^# *\($locale \)/\1/" /etc/locale.gen; done
  locale-gen

  case "${TARGETARCH:-amd64}" in
    amd64) kasm_url=$KASMVNC_URL_AMD64; kasm_sha=$KASMVNC_SHA256_AMD64 ;;
    arm64) kasm_url=$KASMVNC_URL_ARM64; kasm_sha=$KASMVNC_SHA256_ARM64 ;;
    *) echo "nicht unterstützte Architektur: $TARGETARCH" >&2; exit 1 ;;
  esac
  curl -fsSL -o /tmp/kasmvnc.deb "$kasm_url"
  echo "$kasm_sha  /tmp/kasmvnc.deb" | sha256sum -c -
  apt-get install --no-install-recommends -y /tmp/kasmvnc.deb
  test -x /usr/bin/Xvnc
  make-ssl-cert generate-default-snakeoil --force-overwrite
  chmod 755 /etc/ssl/private
  chmod 644 /etc/ssl/private/ssl-cert-snakeoil.key

  useradd --uid "$USER_UID" --create-home --shell /bin/bash user
  mkdir -p /mnt/data
  chown user:user /mnt/data
  apt-get clean
  rm -rf /var/cache/{apt,debconf} /var/lib/apt/lists/* /var/log/{apt,alternatives.log,dpkg.log} /tmp/* /var/tmp/*
EOF

# Commit des Bot-Releases (setzt CI vor jedem Build). Ändert er sich, wird dieser Schritt nicht aus dem
# Build-Cache genommen - sonst bliebe trotz neuem Release die alte Binary im Image.
ARG BOT_REV=unbekannt

# offizielle Bot-Binary aus dem GitHub-Release, gegen den SHA256-Digest der Release-API geprüft
RUN <<EOF
  echo "Bot-Release ${BOT_RELEASE} (Commit ${BOT_REV})"
  asset="kleinanzeigen-bot-linux-${TARGETARCH:-amd64}"
  digest=$(curl -fsSL "https://api.github.com/repos/Second-Hand-Friends/kleinanzeigen-bot/releases/tags/${BOT_RELEASE}" \
    | python3 -c 'import json,sys; a=[x for x in json.load(sys.stdin)["assets"] if x["name"]==sys.argv[1]]; print(a[0]["digest"].split(":")[1])' "$asset")
  curl -fsSL -o /opt/kleinanzeigen-bot "https://github.com/Second-Hand-Friends/kleinanzeigen-bot/releases/download/${BOT_RELEASE}/${asset}"
  echo "$digest  /opt/kleinanzeigen-bot" | sha256sum -c -
  chmod 755 /opt/kleinanzeigen-bot
  /opt/kleinanzeigen-bot version
EOF

COPY docker/upstream/fontconfig-local.conf /etc/fonts/local.conf
COPY docker/upstream/openbox-menu.xml /etc/xdg/openbox/menu.xml
COPY docker/upstream/chromium-flags.sh /etc/chromium.d/kleinanzeigen-bot-flags
COPY docker/upstream/run.sh /opt/run.sh

# uv aus dem GitHub-Release (SHA256-geprüft) - bewusst nicht von ghcr.io
RUN <<EOF
  case "${TARGETARCH:-amd64}" in amd64) triple=x86_64-unknown-linux-gnu ;; arm64) triple=aarch64-unknown-linux-gnu ;; esac
  base="https://github.com/astral-sh/uv/releases/latest/download/uv-${triple}.tar.gz"
  curl -fsSL -o /tmp/uv.tar.gz "$base"
  echo "$(curl -fsSL "${base}.sha256" | cut -d' ' -f1)  /tmp/uv.tar.gz" | sha256sum -c -
  tar -xzf /tmp/uv.tar.gz -C /tmp
  install -m 755 "/tmp/uv-${triple}/uv" /usr/local/bin/uv
  rm -rf /tmp/uv*
  uv --version
EOF
ENV UV_PROJECT_ENVIRONMENT=/opt/ka-mcp/.venv \
    UV_PYTHON=/usr/bin/python3 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /opt/ka-mcp
COPY mcp-server/pyproject.toml mcp-server/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY mcp-server/*.py ./
COPY mcp-server/schemas ./schemas
COPY docker/skeleton ./skeleton
COPY docker/start.sh docker/ka-setup ./
RUN <<EOF
  chmod 755 start.sh ka-setup
  ln -s /opt/ka-mcp/ka-setup /usr/local/bin/ka-setup
  # Start-Skript des Bot-Images (Rechteabgabe + Web-Desktop) übernehmen, am Ende aber den MCP-Server starten
  sed 's#^exec /opt/kleinanzeigen-bot .*#exec /opt/ka-mcp/start.sh "$@"#' /opt/run.sh > /opt/run-mcp.sh
  grep -q '^exec /opt/ka-mcp/start.sh' /opt/run-mcp.sh
  chmod -R a+rX /opt/ka-mcp
EOF

ENV LANG=$DEFAULT_LANG \
    TZ=Europe/Berlin \
    PYTHONUNBUFFERED=1 \
    INIT_SH_FILE='' \
    CONFIG_FILE=/mnt/data/kleinanzeigen/config.yaml \
    KA_TRANSPORT=http \
    KA_HOST=0.0.0.0 \
    KA_PORT=8080 \
    KA_ROOT=/mnt/data/kleinanzeigen \
    KA_STATE_DIR=/mnt/data/state \
    KA_AUTH_FILE=/mnt/data/secrets/auth.json \
    KA_CREDENTIALS_FILE=/mnt/data/secrets/credentials.env \
    KA_SKELETON=/opt/ka-mcp/skeleton \
    KA_BOT_CMD='["/opt/kleinanzeigen-bot"]' \
    KA_INTERACTIVE=1 \
    KA_MESSAGES=demo

EXPOSE 8080 6080
VOLUME /mnt/data
HEALTHCHECK --interval=60s --timeout=5s --start-period=90s CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1
# tini als Prozess 1 räumt beendete Chromium-Unterprozesse ab (der Server selbst tut das nicht)
ENTRYPOINT ["/usr/bin/tini", "--", "/bin/bash", "/opt/run-mcp.sh"]

# ---------------------------------------------------------------------------- Tests (Linux, inkl. PTY)
FROM app AS test
RUN uv sync --frozen
COPY mcp-server/tests ./tests
RUN git config --global user.email test@example.org && git config --global user.name test \
 && uv run --frozen pytest -q -p no:cacheprovider
