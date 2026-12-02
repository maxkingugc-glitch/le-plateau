#!/bin/bash
# Lance "Le plateau" (Windows) sous Wine, dans un bac à sable bubblewrap SANS RÉSEAU :
# le vrai $HOME est masqué et l'app n'a aucune interface réseau (--unshare-net).
# Seul un pont local (pont.py, socket Unix) relie ton navigateur à l'app.
set -u
APP="$HOME/.local/opt/le-plateau"
BASE="$HOME/.local/share/le-plateau"
PORT=8765
export WINEPREFIX="$BASE/prefix" WINEARCH=win64 WINEDEBUG=-all
export WINEDLLOVERRIDES="mscoree,mshtml=d"
URL="http://127.0.0.1:$PORT"
RUN="$BASE/run"; SOCK="$RUN/plateau.sock"
mkdir -p "$WINEPREFIX" "$RUN"; chmod 700 "$RUN"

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

rm -f "$SOCK"
python3 -I "$APP/pont.py" hote "$PORT" "$SOCK" & PONT=$!
trap 'kill $PONT 2>/dev/null' EXIT

# La page est ouverte par l'hôte, pas par Wine.
( for i in $(seq 1 240); do
    if curl -s -o /dev/null -m 1 "$URL/"; then xdg-open "$URL" >/dev/null 2>&1; exit; fi; sleep 0.5
  done ) &

bwrap "${ARGS[@]}" env PLATEAU_OUVRIR=true bash -c '
  python3 -I "$0/pont.py" interne "$1" "$2" &
  exec wine "$0/python/pythonw.exe" -E -s -B "$0/lanceur.py"' "$APP" "$PORT" "$SOCK"
