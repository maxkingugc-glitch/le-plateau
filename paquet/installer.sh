#!/bin/bash
# Déploie le contenu du dépôt dans l'installation (~/.local/opt/le-plateau), installe la sauvegarde
# quotidienne chiffrée (systemd --user) et relance l'app.   Usage : paquet/installer.sh [--sans-lancer]
set -eu
R="$(cd "$(dirname "$0")/.." && pwd)"
O="$HOME/.local/opt/le-plateau"; BASE="$HOME/.local/share/le-plateau"
[ -d "$O/python" ] || { echo "Installation de base absente ($O/python)" >&2; exit 1; }

# Le lanceur ne remplace le code actif que si VERSION a grandi : sinon la modif ne serait pas prise.
ancienne="$(cat "$O/app/VERSION" 2>/dev/null || echo 0)"; nouvelle="$(cat "$R/app/VERSION")"
if [ "$ancienne" = "$nouvelle" ] && ! diff -rq -x __pycache__ "$R/app" "$O/app" >/dev/null 2>&1; then
  echo "Le code a changé mais app/VERSION vaut toujours $nouvelle : augmente-la (ex. 0.22 -> 0.23)." >&2; exit 1
fi

echo "Arrêt de l'app…"
WINEPREFIX="$BASE/prefix" wineserver -k 2>/dev/null || true
pkill -f "$O/proxy.py" 2>/dev/null || true
pkill -f "$O/pont.py" 2>/dev/null || true
pkill -f "$O/clauderelais.py" 2>/dev/null || true
pkill -f "$HOME/.local/bin/le-plateau" 2>/dev/null || true
sleep 2

echo "Copie…"
chmod -R u+w "$O"
rm -rf "$O/app"; cp -a "$R/app" "$O/app"
for f in pont.py proxy.py clauderelais.py sauvegarde.py reseau-bloques.txt; do cp "$R/paquet/$f" "$O/$f"; done
rm -f "$O/reseau-autorises.txt"
find "$O" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
chmod -R go-w "$O"
install -m755 "$R/paquet/le-plateau.sh" "$HOME/.local/bin/le-plateau"

echo "Sauvegarde quotidienne (systemd --user)…"
U="$HOME/.config/systemd/user"; mkdir -p "$U"
cat > "$U/le-plateau-sauvegarde.service" <<UNIT
[Unit]
Description=Sauvegarde chiffrée du plateau
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $O/sauvegarde.py
UNIT
cat > "$U/le-plateau-sauvegarde.timer" <<UNIT
[Unit]
Description=Sauvegarde chiffrée du plateau, chaque nuit
[Timer]
OnCalendar=*-*-* 03:30:00
Persistent=true
RandomizedDelaySec=10m
[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload && systemctl --user enable --now le-plateau-sauvegarde.timer >/dev/null 2>&1 \
  && echo "  minuteur actif : $(systemctl --user list-timers le-plateau-sauvegarde.timer --no-legend | awk '{print $1, $2}')" \
  || echo "  (systemd --user indisponible : lance $O/sauvegarde.py à la main)"

if [ "${1:-}" != "--sans-lancer" ]; then
  echo "Lancement…"
  (nohup "$HOME/.local/bin/le-plateau" >"$BASE/lancement.log" 2>&1 &)
  for i in $(seq 1 60); do curl -s -o /dev/null -m 1 http://127.0.0.1:8765/ && { echo "App prête : http://127.0.0.1:8765"; exit 0; }; sleep 1; done
  echo "L'app ne répond pas : voir $BASE/lancement.log" >&2; exit 1
fi
