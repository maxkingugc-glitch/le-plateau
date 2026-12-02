"""Pont local : relie le navigateur (hors du bac à sable) à l'app (dedans).

Le bac à sable n'a AUCUNE interface réseau (bwrap --unshare-net), donc
127.0.0.1 n'y est pas celui de l'hôte. Seul un socket Unix traverse.

  pont.py hote    PORT SOCKET   écoute 127.0.0.1:PORT (hôte) -> SOCKET
  pont.py interne PORT SOCKET   écoute SOCKET (dedans)       -> 127.0.0.1:PORT
"""
import os
import socket
import sys
import threading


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
    a.close()
    b.close()


def main():
    mode, port, chemin = sys.argv[1], int(sys.argv[2]), sys.argv[3]
    if mode == "hote":
        ecoute = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ecoute.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ecoute.bind(("127.0.0.1", port))           # jamais 0.0.0.0
        def vers():
            s = socket.socket(socket.AF_UNIX)
            s.connect(chemin)
            return s
    else:
        try:
            os.unlink(chemin)
        except OSError:
            pass
        ecoute = socket.socket(socket.AF_UNIX)
        ecoute.bind(chemin)
        os.chmod(chemin, 0o600)
        def vers():
            s = socket.socket()
            s.connect(("127.0.0.1", port))
            return s
    ecoute.listen(64)
    while True:
        c, _ = ecoute.accept()
        try:
            d = vers()
        except OSError:
            c.close()
            continue
        threading.Thread(target=relais, args=(c, d), daemon=True).start()


main()
