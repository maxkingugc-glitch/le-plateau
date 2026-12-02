"""Coupe-circuit réseau : l'app ne parle QU'À cette machine.

Chargé par chemins.py, donc avant tout autre module. Toute connexion vers
autre chose que la boucle locale (127.0.0.0/8, ::1) ou un socket Unix est
refusée, et la résolution de noms de domaine échoue. Les programmes
externes qui sortent sur Internet (Claude Code, yt-dlp, curl, git, ssh...)
sont refusés au lancement.

C'est une ceinture de plus : le lanceur démarre déjà l'app dans un bac à
sable sans interface réseau (bwrap --unshare-net).
"""
import ipaddress
import os
import socket
import subprocess

REFUSE = "Réseau désactivé : cette copie de l'app ne contacte aucun serveur externe."
PROGRAMMES_BLOQUES = {"claude", "yt-dlp", "curl", "wget", "ssh", "scp", "sftp", "git",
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


_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


def _connect_garde(self, adresse):
    if not _adresse_locale(adresse):
        raise OSError(REFUSE)
    return _connect(self, adresse)


def _connect_ex_garde(self, adresse):
    if not _adresse_locale(adresse):
        return 101                                  # ENETUNREACH
    return _connect_ex(self, adresse)


def _getaddrinfo_garde(hote, *a, **k):
    if not _local(hote):
        raise socket.gaierror(-2, REFUSE)
    return _getaddrinfo(hote, *a, **k)


def _sendto_garde(self, *a):
    adresse = a[-1]
    if self.type == socket.SOCK_DGRAM and not _adresse_locale(adresse):
        raise OSError(REFUSE)
    return _sendto(self, *a)


_sendto = socket.socket.sendto
socket.socket.connect = _connect_garde
socket.socket.connect_ex = _connect_ex_garde
socket.socket.sendto = _sendto_garde
socket.getaddrinfo = _getaddrinfo_garde

_popen_init = subprocess.Popen.__init__


def _popen_garde(self, args, *a, **k):
    prog = args if isinstance(args, (str, bytes)) else (args[0] if args else "")
    nom = os.path.basename(os.fsdecode(prog)).lower().split()[0] if prog else ""
    if nom.endswith(".exe"):
        nom = nom[:-4]
    if nom in PROGRAMMES_BLOQUES:
        raise OSError(f"{REFUSE} ({nom} refusé)")
    return _popen_init(self, args, *a, **k)


subprocess.Popen.__init__ = _popen_garde
