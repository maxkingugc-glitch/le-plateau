"""Coupe-circuit réseau : le code de l'app ne se connecte QU'À la boucle locale.

Chargé par chemins.py, donc avant tout autre module. Toute connexion
directe vers autre chose que 127.0.0.0/8, ::1 ou un socket Unix est refusée,
et la résolution de noms de domaine échoue. Internet n'est atteignable
que par le proxy local (127.0.0.1:3128, variables HTTP(S)_PROXY), qui le
relaie vers le proxy filtrant de l'hôte (proxy.py) : seuls les sites de
reseau-bloques.txt (serveurs du créateur) sont refusés. Les outils réseau génériques (curl, git,
ssh...) sont refusés au lancement ; claude et yt-dlp restent permis, ils
passent eux aussi par le proxy.

C'est une ceinture de plus : le lanceur démarre déjà l'app dans un bac à
sable sans interface réseau (bwrap --unshare-net).
"""
import ipaddress
import os
import socket
import subprocess

REFUSE = "Réseau : connexion refusée (serveur du créateur, ou connexion directe hors proxy)."
PROGRAMMES_BLOQUES = {"curl", "wget", "ssh", "scp", "sftp", "git",
                      "pip", "pip3", "npm", "npx", "ftp", "telnet", "nc", "ncat", "socat"}


def _local(hote):
    if hote in (None, "", "localhost", "ip6-localhost"):
        return True
    if isinstance(hote, bytes):
        hote = hote.decode("ascii", "ignore")
    try:
        return ipaddress.ip_address(str(hote).split("%")[0]).is_loopback
    except ValueError:
        return False


def _adresse_locale(adresse):
    if isinstance(adresse, (str, bytes)):          # AF_UNIX
        return True
    if isinstance(adresse, tuple) and adresse:
        return _local(adresse[0])
    return False


# Deux modes. PROXY (Linux, bac à sable) : seule la boucle locale est joignable, Internet passe
# par proxy.py. DIRECT (Windows, pas de bac à sable) : tout est permis SAUF les serveurs du
# créateur de l'app (reseau-bloques.txt), refusés dès la résolution du nom.
PROXY = bool(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"))


def _bloques():
    exact, suffixes = set(), []
    try:
        lignes = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "reseau-bloques.txt"), encoding="utf-8").read().splitlines()
    except OSError:
        return exact, suffixes
    for l in lignes:
        l = l.split("#")[0].strip().lower()
        if not l or "/" in l:
            continue
        if l.startswith("*."):
            suffixes.append(l[2:])
        else:
            exact.add(l)
    return exact, suffixes


_EXACT, _SUFFIXES = _bloques()


def _bloque(hote):
    if isinstance(hote, bytes):
        hote = hote.decode("ascii", "ignore")
    h = str(hote or "").lower().rstrip(".")
    return h in _EXACT or any(h == s or h.endswith("." + s) for s in _SUFFIXES)


_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


def _connect_garde(self, adresse):
    if PROXY and not _adresse_locale(adresse):
        raise OSError(REFUSE)
    return _connect(self, adresse)


def _connect_ex_garde(self, adresse):
    if PROXY and not _adresse_locale(adresse):
        return 101                                  # ENETUNREACH
    return _connect_ex(self, adresse)


def _getaddrinfo_garde(hote, *a, **k):
    if (PROXY and not _local(hote)) or _bloque(hote):
        raise socket.gaierror(-2, REFUSE)
    return _getaddrinfo(hote, *a, **k)


def _sendto_garde(self, *a):
    adresse = a[-1]
    if PROXY and self.type == socket.SOCK_DGRAM and not _adresse_locale(adresse):
        raise OSError(REFUSE)
    return _sendto(self, *a)


_sendto = socket.socket.sendto
socket.socket.connect = _connect_garde
socket.socket.connect_ex = _connect_ex_garde
socket.socket.sendto = _sendto_garde
socket.getaddrinfo = _getaddrinfo_garde

_popen_init = subprocess.Popen.__init__
_CLAUDE = os.environ.get("PLATEAU_CLAUDE", "").strip().lower().replace("/", "\\")
_SHIM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_shim.py")


def _popen_garde(self, args, *a, **k):
    # Sous Wine, Claude Code (programme Linux) passe par le relais du lanceur.
    if (_CLAUDE and not isinstance(args, (str, bytes)) and args
            and str(args[0]).lower().replace("/", "\\") == _CLAUDE):
        import sys
        args = [sys.executable, "-E", "-s", "-B", _SHIM, *args[1:]]
        return _popen_init(self, args, *a, **k)
    prog = args if isinstance(args, (str, bytes)) else (args[0] if args else "")
    nom = os.path.basename(os.fsdecode(prog)).lower().split()[0] if prog else ""
    if nom.endswith(".exe"):
        nom = nom[:-4]
    if nom in PROGRAMMES_BLOQUES:
        raise OSError(f"{REFUSE} ({nom} refusé)")
    return _popen_init(self, args, *a, **k)


subprocess.Popen.__init__ = _popen_garde
