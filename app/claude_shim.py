"""Côté Windows (Wine) : transmet un appel `claude ...` au relais Linux.

Même interface qu'un programme : arguments, stdin, stdout, stderr, code de
sortie. Lancé par reseau.py à la place du chemin Linux de Claude Code.
"""
import json
import os
import socket
import struct
import sys
import threading

s = socket.create_connection(("127.0.0.1", int(os.environ.get("PLATEAU_CLAUDE_PORT", "3129"))))
s.sendall(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd()}).encode() + b"\n")


def envoyer():
    try:
        while True:
            d = sys.stdin.buffer.read1(65536)
            if not d:
                break
            s.sendall(d)
    except (OSError, ValueError):
        pass
    try:
        s.shutdown(socket.SHUT_WR)
    except OSError:
        pass


threading.Thread(target=envoyer, daemon=True).start()


def lire(n):
    b = b""
    while len(b) < n:
        d = s.recv(n - len(b))
        if not d:
            raise EOFError
        b += d
    return b


code = 1
try:
    while True:
        canal, n = struct.unpack(">BI", lire(5))
        data = lire(n) if n else b""
        if canal == 3:
            code = int(data or 1)
            break
        flux = sys.stdout.buffer if canal == 1 else sys.stderr.buffer
        flux.write(data)
        flux.flush()
except (EOFError, OSError):
    pass
sys.exit(code)
