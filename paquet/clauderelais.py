"""Relais Claude Code (côté Linux, DANS le bac à sable).

Wine ne sait pas lancer un programme Linux avec des pipes : l'app (Windows)
passe par claude_shim.py, qui parle à ce relais sur 127.0.0.1:PORT. Le relais
lance le vrai `claude` (réseau : seulement le proxy filtré) et renvoie
stdout / stderr / code de sortie. Il n'écoute que la boucle locale du bac à
sable et ne lance QUE le programme donné au démarrage.

  clauderelais.py PORT CHEMIN_CLAUDE
"""
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading

PORT, CLAUDE = int(sys.argv[1]), sys.argv[2]
PREFIXE = os.environ.get("WINEPREFIX", "")


def unix(p):
    """C:\\users\\... -> chemin Linux du préfixe Wine ; Z:\\... -> /..."""
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if not m:
        return p
    reste = m.group(2).replace("\\", "/")
    return "/" + reste if m.group(1).lower() == "z" else f"{PREFIXE}/drive_{m.group(1).lower()}/{reste}"


def lire_ligne(c):
    b = b""
    while not b.endswith(b"\n"):
        d = c.recv(1)
        if not d:
            break
        b += d
    return b


def trame(c, canal, data):
    c.sendall(struct.pack(">BI", canal, len(data)) + data)


def servir(c):
    try:
        req = json.loads(lire_ligne(c))
        args = [unix(a) if isinstance(a, str) else a for a in req.get("args", [])]
        cwd = unix(req.get("cwd") or "") or None
        if cwd and not os.path.isdir(cwd):
            cwd = None
        p = subprocess.Popen([CLAUDE, *args], cwd=cwd, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def entree():
            try:
                while True:
                    d = c.recv(65536)
                    if not d:
                        break
                    p.stdin.write(d)
                    p.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    p.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=entree, daemon=True).start()

        def sortie(flux, canal):
            try:
                while True:
                    d = flux.read1(65536)
                    if not d:
                        break
                    trame(c, canal, d)
            except OSError:
                pass
        t = [threading.Thread(target=sortie, args=(p.stdout, 1)),
             threading.Thread(target=sortie, args=(p.stderr, 2))]
        for x in t:
            x.start()
        for x in t:
            x.join()
        trame(c, 3, str(p.wait()).encode())
    except Exception:                                           # noqa: BLE001
        pass
    finally:
        c.close()


s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", PORT))
s.listen(16)
while True:
    c, _ = s.accept()
    threading.Thread(target=servir, args=(c,), daemon=True).start()
