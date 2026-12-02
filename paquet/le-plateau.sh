#!/bin/bash
# Lance "Le plateau" (Windows) sous Wine, dans un bac à sable bubblewrap SANS CARTE RÉSEAU
# (--unshare-net) : le vrai $HOME est masqué et l'app ne peut joindre Internet que par le
# proxy filtrant proxy.py, qui tourne ICI, hors du bac à sable, et n'accepte que les sites
# de reseau-autorises.txt (ajouts : ~/.local/share/le-plateau/reseau-autorises.txt).
# Des ponts (pont.py, sockets Unix) relient ton navigateur et ton téléphone à l'app.
set -u
APP="$HOME/.local/opt/le-plateau"
BASE="$HOME/.local/share/le-plateau"
PORT=8765; PORT_TEL=$((PORT+1)); PORT_PROXY=3128
export WINEPREFIX="$BASE/prefix" WINEARCH=win64 WINEDEBUG=-all
export WINEDLLOVERRIDES="mscoree,mshtml=d"
URL="http://127.0.0.1:$PORT"
RUN="$BASE/run"; CONF="$BASE/claude"
mkdir -p "$WINEPREFIX" "$RUN" "$CONF"; chmod 700 "$RUN"

# Déjà lancé : on rouvre juste la page.
if curl -s -o /dev/null -m 1 "$URL/"; then xdg-open "$URL" >/dev/null 2>&1; exit 0; fi

command -v wine >/dev/null || { notify-send "Le plateau" "Wine n'est pas installé" 2>/dev/null; echo "wine manquant" >&2; exit 1; }
command -v bwrap >/dev/null || { notify-send "Le plateau" "bubblewrap manquant" 2>/dev/null; exit 1; }

ARGS=(--ro-bind / / --dev-bind /dev /dev --proc /proc
      --tmpfs "$HOME" --tmpfs /tmp --tmpfs "${XDG_RUNTIME_DIR:-/run/user/$UID}"
      --bind "$WINEPREFIX" "$WINEPREFIX" --ro-bind "$APP" "$APP" --bind "$RUN" "$RUN"
      --unshare-pid --unshare-ipc --unshare-uts --unshare-net --die-with-parent --new-session)
[ -d /tmp/.X11-unix ] && ARGS+=(--ro-bind /tmp/.X11-unix /tmp/.X11-unix)
[ -n "${XAUTHORITY:-}" ] && [ -f "$XAUTHORITY" ] && ARGS+=(--ro-bind "$XAUTHORITY" "$XAUTHORITY")

# Claude Code (monteur IA) : le programme en lecture seule, un dossier de config PROPRE
# (ni ton historique ni tes projets) et seulement ton fichier de connexion.
CLAUDE=""
if [ -x "$HOME/.local/bin/claude" ] && [ -d "$HOME/.local/share/claude" ]; then
  CLAUDE="$(readlink -f "$HOME/.local/bin/claude")"
  ARGS+=(--ro-bind "$HOME/.local/share/claude" "$HOME/.local/share/claude"
         --ro-bind "$HOME/.local/bin/claude" "$HOME/.local/bin/claude" --bind "$CONF" "$CONF")
  if [ -f "$HOME/.claude/.credentials.json" ]; then
    touch "$CONF/.credentials.json"
    ARGS+=(--bind "$HOME/.claude/.credentials.json" "$CONF/.credentials.json")
  fi
fi

# Adresse de l'ordinateur sur le wifi (pour le téléphone) : le bac à sable ne la voit pas.
IPLAN="$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1)"

rm -f "$RUN"/*.sock
python3 -I "$APP/proxy.py" "$RUN/proxy.sock" "$APP/reseau-autorises.txt" \
        "$BASE/reseau-autorises.txt" "$BASE/reseau-refuses.log" & P1=$!
python3 -I "$APP/pont.py" tcp2unix 127.0.0.1 "$PORT" "$RUN/plateau.sock" & P2=$!
python3 -I "$APP/pont.py" tcp2unix 0.0.0.0 "$PORT_TEL" "$RUN/tel.sock" lan & P3=$!
trap 'kill $P1 $P2 $P3 2>/dev/null' EXIT

# La page est ouverte par l'hôte, pas par Wine.
( for i in $(seq 1 240); do
    if curl -s -o /dev/null -m 1 "$URL/"; then xdg-open "$URL" >/dev/null 2>&1; exit; fi; sleep 0.5
  done ) &

PROXY="http://127.0.0.1:$PORT_PROXY"
bwrap "${ARGS[@]}" env PLATEAU_OUVRIR=true \
  HTTP_PROXY="$PROXY" HTTPS_PROXY="$PROXY" http_proxy="$PROXY" https_proxy="$PROXY" \
  NO_PROXY="127.0.0.1,localhost" no_proxy="127.0.0.1,localhost" \
  PLATEAU_IP_LAN="$IPLAN" CLAUDE_CONFIG_DIR="$CONF" \
  DISABLE_TELEMETRY=1 DISABLE_ERROR_REPORTING=1 DISABLE_AUTOUPDATER=1 \
  CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
  PLATEAU_CLAUDE="${CLAUDE:+Z:${CLAUDE//\//\\}}" CLAUDE_BIN="$CLAUDE" \
  bash -c '
  python3 -I "$0/pont.py" unix2tcp "$1/plateau.sock" "$2" &
  python3 -I "$0/pont.py" unix2tcp "$1/tel.sock" "$3" &
  python3 -I "$0/pont.py" tcp2unix 127.0.0.1 "$4" "$1/proxy.sock" &
  [ -n "$CLAUDE_BIN" ] && python3 -I "$0/clauderelais.py" 3129 "$CLAUDE_BIN" &
  exec wine "$0/python/pythonw.exe" -E -s -B "$0/lanceur.py"' "$APP" "$RUN" "$PORT" "$PORT_TEL" "$PORT_PROXY"
