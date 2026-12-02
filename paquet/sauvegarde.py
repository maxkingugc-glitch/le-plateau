#!/usr/bin/env python3
"""Sauvegarde chiffrée des données du Plateau (tourne sur TA machine, hors du bac à sable).

  sauvegarde.py                     sauvegarde maintenant (aussi lancée chaque nuit par systemd)
  sauvegarde.py liste               les sauvegardes existantes
  sauvegarde.py restaurer FICHIER [DOSSIER]
                                    déchiffre dans DOSSIER (défaut ~/Restauration-le-plateau/<date>),
                                    sans JAMAIS toucher aux données vivantes

Contenu : la base (copie cohérente via l'API de sauvegarde SQLite), clips, séries, clés API.
Exclus (se refont) : output/, .versions/, .maj/, _tmp/, caches.
Chiffrement : gpg AES-256, passphrase dans ~/.config/le-plateau/sauvegarde.key.
COPIE CETTE CLÉ AILLEURS (gestionnaire de mots de passe, clé USB) : sans elle, une sauvegarde
est illisible, et si elle ne vit que sur ce disque, elle ne protège pas d'une panne du disque.
Destination : $LE_PLATEAU_SAUVEGARDES ou ~/Sauvegardes/le-plateau (mets-la sur un autre disque).
"""
import base64
import datetime
import glob
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".local/share/le-plateau"
DEST = Path(os.environ.get("LE_PLATEAU_SAUVEGARDES") or HOME / "Sauvegardes/le-plateau")
CLE = HOME / ".config/le-plateau/sauvegarde.key"
GARDER_JOURS, GARDER_SEMAINES = 14, 8
EXCLURE = ["output", ".versions", ".maj", "_tmp", "__pycache__", ".cache", "cache",
           "./*.db", "./*.db-wal", "./*.db-shm", "./*.db-journal", "*.part"]


def notifier(titre, texte):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Le plateau", titre, texte], check=False)


def donnees():
    trouves = [Path(p) for p in glob.glob(str(BASE / "prefix/drive_c/users/*/Le plateau"))
               if "/Public/" not in p]
    for t in trouves:
        if t.is_dir():
            return t
    sys.exit("Dossier de données introuvable (le plateau n'a jamais été lancé ?)")


def cle():
    if not CLE.exists():
        CLE.parent.mkdir(parents=True, exist_ok=True)
        CLE.write_text(base64.b64encode(secrets.token_bytes(36)).decode() + "\n")
        CLE.chmod(0o600)
        print(f"Clé créée : {CLE}\n  >>> COPIE-LA AILLEURS (sans elle les sauvegardes sont illisibles).")
        notifier("Sauvegarde du plateau", f"Clé de chiffrement créée : copie {CLE} ailleurs.")
    return CLE


def gpg(*a):
    return ["gpg", "--batch", "--yes", "--quiet", "--pinentry-mode", "loopback",
            "--passphrase-file", str(cle()), *a]


def sauvegarder():
    src = donnees()
    DEST.mkdir(parents=True, exist_ok=True)
    nom = DEST / f"plateau-{datetime.datetime.now():%Y%m%d-%H%M}.tar.zst.gpg"
    part = nom.with_suffix(nom.suffix + ".part")
    with tempfile.TemporaryDirectory() as tmp:
        # La base tourne en WAL pendant que l'app est ouverte : on en prend une copie cohérente.
        # Rangée dans .snapshot/ : les « *.db » vivants (WAL ouvert) sont exclus à la racine.
        (Path(tmp) / ".snapshot").mkdir()
        for db in src.glob("*.db"):
            a, b = sqlite3.connect(f"file:{db}?mode=ro", uri=True), sqlite3.connect(Path(tmp) / ".snapshot" / db.name)
            with b:
                a.backup(b)
            a.close(); b.close()
        tar = ["tar", "-cf", "-", "--no-wildcards-match-slash", *[f"--exclude={e}" for e in EXCLURE],
               "-C", str(src), ".", "-C", tmp, "./.snapshot"]
        with open(part, "wb") as sortie:
            p1 = subprocess.Popen(tar, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p2 = subprocess.Popen(["zstd", "-T0", "-3", "-q"], stdin=p1.stdout, stdout=subprocess.PIPE)
            p3 = subprocess.Popen(gpg("--symmetric", "--cipher-algo", "AES256"), stdin=p2.stdout, stdout=sortie)
            p1.stdout.close(); p2.stdout.close()
            codes = [p3.wait(), p2.wait(), p1.wait()]
            err = p1.stderr.read().decode()[-300:]
    # tar rend 1 quand un fichier change pendant la lecture : la copie reste utilisable.
    if codes[0] or codes[1] or codes[2] > 1:
        part.unlink(missing_ok=True)
        notifier("Sauvegarde du plateau : échec", err or "voir la console")
        sys.exit(f"Échec (codes {codes}) {err}")
    if not verifier(part):
        part.unlink(missing_ok=True)
        notifier("Sauvegarde du plateau : échec", "la copie n'est pas relisible")
        sys.exit("La copie n'est pas relisible : supprimée.")
    os.replace(part, nom)
    nom.chmod(0o600)
    elaguer()
    taille = nom.stat().st_size / 1e6
    print(f"OK  {nom}  ({taille:.1f} Mo)")
    notifier("Sauvegarde du plateau", f"{nom.name} · {taille:.1f} Mo")


def verifier(f):
    """Déchiffre et lit toute l'archive : une sauvegarde qu'on ne sait pas relire ne vaut rien."""
    p1 = subprocess.Popen(gpg("-d", str(f)), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p2 = subprocess.Popen(["zstd", "-dc"], stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p3 = subprocess.Popen(["tar", "-tf", "-"], stdin=p2.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    p1.stdout.close(); p2.stdout.close()
    return p3.wait() == 0 and p2.wait() == 0 and p1.wait() == 0


def elaguer():
    fichiers = sorted(DEST.glob("plateau-*.tar.zst.gpg"), reverse=True)
    garde = set(fichiers[:GARDER_JOURS])
    semaines = set()
    for f in fichiers[GARDER_JOURS:]:
        d = datetime.datetime.strptime(f.name[8:21], "%Y%m%d-%H%M")
        sem = d.isocalendar()[:2]
        if sem not in semaines and len(semaines) < GARDER_SEMAINES:
            semaines.add(sem); garde.add(f)
    for f in fichiers:
        if f not in garde:
            f.unlink()


def liste():
    for f in sorted(DEST.glob("plateau-*.tar.zst.gpg"), reverse=True):
        print(f"{f.stat().st_size / 1e6:8.1f} Mo  {f}")


def restaurer(fichier, dossier=None):
    dossier = Path(dossier or HOME / "Restauration-le-plateau" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
    if dossier.exists() and any(dossier.iterdir()):
        sys.exit(f"{dossier} n'est pas vide.")
    dossier.mkdir(parents=True, exist_ok=True)
    p1 = subprocess.Popen(gpg("-d", fichier), stdout=subprocess.PIPE)
    p2 = subprocess.Popen(["zstd", "-dc"], stdin=p1.stdout, stdout=subprocess.PIPE)
    p3 = subprocess.Popen(["tar", "-xf", "-", "-C", str(dossier)], stdin=p2.stdout)
    p1.stdout.close(); p2.stdout.close()
    if p3.wait() or p2.wait() or p1.wait():
        sys.exit("Restauration échouée (mauvaise clé ?)")
    snap = dossier / ".snapshot"
    if snap.is_dir():                       # les bases : la copie cohérente prend la place
        for db in snap.glob("*.db"):
            os.replace(db, dossier / db.name)
        shutil.rmtree(snap, ignore_errors=True)
    print(f"Restauré dans {dossier}\nPour remplacer les données : ferme le plateau puis copie ce dossier "
          f"par-dessus {donnees()} (garde l'ancien à côté).")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sauvegarder()
    elif a[0] == "liste":
        liste()
    elif a[0] == "restaurer" and len(a) >= 2:
        restaurer(a[1], a[2] if len(a) > 2 else None)
    else:
        sys.exit(__doc__)
