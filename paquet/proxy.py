"""Proxy filtrant : la SEULE porte de sortie du bac à sable.

Il tourne sur ta machine, HORS du bac à sable (l'app ne peut donc pas le
modifier). Le bac à sable n'a aucune carte réseau : tout ce qui sort passe
ici, par un socket Unix. Un site de la liste noire est refusé
(403) et noté dans reseau-refuses.log ; un nom qui pointe vers une adresse
privée (réseau local, boucle locale) est refusé aussi.

  proxy.py SOCKET LISTE_NOIRE FICHIER_PERSO JOURNAL
"""
import ipaddress
import os
import socket
import sys
import threading
import time

SOCK, DEFAUT, PERSO, JOURNAL = sys.argv[1:5]
PORTS = {80, 443}
_cache = {"t": 0.0, "m": (0, 0), "regles": ([], [])}


def _charger():
    try:
        m = (os.stat(DEFAUT).st_mtime, os.stat(PERSO).st_mtime if os.path.exists(PERSO) else 0)
    except OSError:
        m = (0, 0)
    if m == _cache["m"] and _cache["m"] != (0, 0):
        return _cache["regles"]
    exact, suffixes = [], []
    for f in (DEFAUT, PERSO):
        try:
            lignes = open(f, encoding="utf-8").read().splitlines()
        except OSError:
            continue
        for l in lignes:
            l = l.split("#")[0].strip().lower()
            if not l or "/" in l:        # un chemin n'est pas visible dans un tunnel HTTPS
                continue
            if l.startswith("*."):
                suffixes.append(l[2:])
            else:
                exact.append(l)
    _cache.update(m=m, regles=(exact, suffixes))
    return _cache["regles"]


def autorise(hote):
    hote = hote.lower().rstrip(".")
    exact, suffixes = _charger()
    return not (hote in exact or any(hote == s or hote.endswith("." + s) for s in suffixes))


def refuse(hote, raison):
    try:
        with open(JOURNAL, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] refusé {hote} ({raison})\n")
    except OSError:
        pass


def public(hote, port):
    infos = socket.getaddrinfo(hote, port, type=socket.SOCK_STREAM)
    for i in infos:
        ip = ipaddress.ip_address(i[4][0])
        if not ip.is_global:
            return None
    return infos[0]


def repondre(c, code, texte):
    try:
        c.sendall(f"HTTP/1.1 {code} {texte}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    except OSError:
        pass


def relais(a, b):
    def sens(x, y):
        try:
            while True:
                d = x.recv(65536)
                if not d:
                    break
                y.sendall(d)
        except OSError:
            pass
        finally:
            for s in (x, y):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
    threading.Thread(target=sens, args=(a, b), daemon=True).start()
    sens(b, a)


def servir(c):
    try:
        tete = b""
        while b"\r\n\r\n" not in tete and len(tete) < 65536:
            d = c.recv(4096)
            if not d:
                return
            tete += d
        ligne, _, reste = tete.partition(b"\r\n")
        methode, cible, *_ = ligne.decode("latin-1").split(" ")
        if methode.upper() == "CONNECT":
            hote, _, port = cible.rpartition(":")
            hote, port = hote.strip("[]"), int(port or 443)
            envoi = b""
            corps = tete.partition(b"\r\n\r\n")[2]
        else:
            from urllib.parse import urlsplit
            u = urlsplit(cible)
            if u.scheme != "http" or not u.hostname:
                return repondre(c, 400, "Bad Request")
            hote, port = u.hostname, u.port or 80
            chemin = (u.path or "/") + ("?" + u.query if u.query else "")
            entetes = [h for h in reste.partition(b"\r\n\r\n")[0].split(b"\r\n")
                       if not h.lower().startswith((b"proxy-", b"connection:"))]
            envoi = (f"{methode} {chemin} HTTP/1.1\r\n".encode() + b"\r\n".join(entetes)
                     + b"\r\nConnection: close\r\n\r\n" + tete.partition(b"\r\n\r\n")[2])
            corps = b""
        if port not in PORTS:
            refuse(f"{hote}:{port}", "port")
            return repondre(c, 403, "Forbidden")
        if not autorise(hote):
            refuse(hote, "liste noire")
            return repondre(c, 403, "Forbidden")
        try:
            info = public(hote, port)
        except OSError:
            return repondre(c, 502, "Bad Gateway")
        if not info:
            refuse(hote, "adresse privée")
            return repondre(c, 403, "Forbidden")
        d = socket.socket(info[0], socket.SOCK_STREAM)
        d.settimeout(20)
        try:
            d.connect(info[4])
        except OSError:
            return repondre(c, 502, "Bad Gateway")
        d.settimeout(None)
        if methode.upper() == "CONNECT":
            c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if corps:
                d.sendall(corps)
        else:
            d.sendall(envoi)
        relais(c, d)
    except Exception:                                           # noqa: BLE001
        pass
    finally:
        c.close()


def main():
    try:
        os.unlink(SOCK)
    except OSError:
        pass
    s = socket.socket(socket.AF_UNIX)
    s.bind(SOCK)
    os.chmod(SOCK, 0o600)
    s.listen(128)
    while True:
        c, _ = s.accept()
        threading.Thread(target=servir, args=(c,), daemon=True).start()


main()
