"""Ponts locaux entre l'hôte et le bac à sable (qui n'a aucune carte réseau).

  pont.py tcp2unix HOTE PORT SOCKET [lan]
        écoute HOTE:PORT et relaie vers SOCKET. Avec « lan », seuls les
        pairs du réseau local (adresses privées) sont acceptés.
  pont.py unix2tcp SOCKET PORT
        écoute SOCKET et relaie vers 127.0.0.1:PORT (dans le bac à sable).
"""
import ipaddress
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


def prive(ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_private or a.is_loopback or a.is_link_local or a in ipaddress.ip_network("100.64.0.0/10")


def main():
    mode = sys.argv[1]
    if mode == "tcp2unix":
        hote, port, chemin = sys.argv[2], int(sys.argv[3]), sys.argv[4]
        lan = sys.argv[5:] == ["lan"]
        ecoute = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ecoute.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ecoute.bind((hote, port))
        def vers():
            s = socket.socket(socket.AF_UNIX)
            s.connect(chemin)
            return s
    else:
        chemin, port = sys.argv[2], int(sys.argv[3])
        lan = False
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
        c, pair = ecoute.accept()
        if lan and not prive(pair[0]):
            c.close()
            continue
        try:
            d = vers()
        except OSError:
            c.close()
            continue
        threading.Thread(target=relais, args=(c, d), daemon=True).start()


main()
