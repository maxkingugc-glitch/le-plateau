#!/bin/bash
# Construit l'installateur Windows : windows/sortie/Le-plateau-Setup-<version>.exe
# Il faut : makensis (apt install nsis), python3 avec Pillow, et une installation Linux déjà en place
# (~/.local/opt/le-plateau) dont on reprend les OUTILS Windows (python/, bin/ : Python embarqué,
# ffmpeg, whisper, yt-dlp), qui ne sont pas dans le dépôt. Le code vient de app/ et paquet/.
set -eu
R="$(cd "$(dirname "$0")/.." && pwd)"; O="$HOME/.local/opt/le-plateau"; W="$R/windows"
VERSION="$(tr -d '[:space:]' < "$R/app/VERSION")"
[ -d "$O/python" ] && [ -d "$O/bin" ] || { echo "Outils Windows introuvables dans $O" >&2; exit 1; }
B="$W/build"; rm -rf "$B"; mkdir -p "$B/paquet" "$W/sortie"
cp -a "$O/python" "$O/bin" "$B/paquet/"
cp -a "$R/app" "$B/paquet/app"
cp "$R/paquet/lanceur.py" "$B/paquet/lanceur.py"
cp "$O/Le plateau.bat" "$O/Si l'app ne s'ouvre pas.html" "$B/paquet/"
find "$B" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
python3 - "$HOME/.local/share/le-plateau/icone.png" "$B/icone.ico" <<'PY'
import struct, sys
from PIL import Image
im = Image.open(sys.argv[1]).convert("RGBA")
tailles = (16, 32, 48, 64)
imgs = []
for t in tailles:
    r = im.resize((t, t), Image.LANCZOS)
    px = r.load()
    xor = b"".join(bytes((px[x, y][2], px[x, y][1], px[x, y][0], px[x, y][3])) for y in range(t - 1, -1, -1) for x in range(t))
    masque_ligne = ((t + 31) // 32) * 4
    and_ = bytes(masque_ligne * t)
    hdr = struct.pack("<IiiHHIIiiII", 40, t, t * 2, 1, 32, 0, len(xor) + len(and_), 0, 0, 0, 0)
    imgs.append(hdr + xor + and_)
out = struct.pack("<HHH", 0, 1, len(imgs)); off = 6 + 16 * len(imgs)
for t, d in zip(tailles, imgs):
    out += struct.pack("<BBBBHHII", t, t, 0, 0, 1, 32, len(d), off); off += len(d)
open(sys.argv[2], "wb").write(out + b"".join(imgs))
PY
SORTIE="$W/sortie/Le-plateau-Setup-$VERSION.exe"
makensis -V2 -DVERSION="$VERSION" -DSORTIE="$SORTIE" -DPAQUET="$B/paquet" -DICONE="$B/icone.ico" "$W/le-plateau.nsi"
rm -rf "$B"
ls -la "$SORTIE"; sha256sum "$SORTIE"
