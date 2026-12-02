"""Le LANCEUR de l'app installee, en Python : celui de Windows.

Il refait, ligne pour ligne, ce que fait le lanceur bash du .app Mac
(faire-l-app.command, section 5) — Windows n'a pas de bash. Ecrit en
Python, il se teste aussi sur un Mac : c'est la seule partie du paquet
Windows qu'on peut verifier sans PC.

  - Le CODE ACTIF vit dans ~/Le plateau/App (modifiable, remplace par les
    mises a jour) ; le paquet n'en garde que la version de depart (app/).
  - Une mise a jour preparee (maj.py) est installee au redemarrage ; si
    elle ne repond pas, la precedente revient toute seule et la version
    est notee « refusee ».
  - LA PORTE (garde.py) passe avant le serveur, et la VEILLE la repasse
    toutes les 12 h : un code retire referme l'app sur « Code d'accès ».
  - Code de sortie du serveur : 3 = redemarrer, 0 = quitter.

Les outils du paquet (bin/) passent devant ceux du systeme dans le PATH ;
Python part en -E -s -B : ni variables PYTHON*, ni paquets de
l'utilisateur, et rien n'est ecrit dans le paquet.
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

R = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"
PY = sys.executable
# pythonw (sans console) pour le serveur sous Windows : sinon une fenetre
# noire reste ouverte tant que le plateau tourne.
if WINDOWS and Path(PY).name.lower() == "python.exe":
    _w = Path(PY).with_name("pythonw.exe")
    if _w.exists():
        PY = str(_w)
SANS_FENETRE = 0x08000000 if WINDOWS else 0          # CREATE_NO_WINDOW

env = dict(os.environ)
env["PATH"] = str(R / "bin") + os.pathsep + env.get("PATH", "")
env.setdefault("PLATEAU_DONNEES", str(Path.home() / "Le plateau"))
env["PLATEAU_SANS_NAVIGATEUR"] = "1"
env["PYTHONDONTWRITEBYTECODE"] = "1"
PORT = int(env.get("REMIXER_PORT") or 8765)
env["REMIXER_PORT"] = str(PORT)
OUVRIR = env.get("PLATEAU_OUVRIR", "")              # « true » = un essai, pas de navigateur

D = Path(env["PLATEAU_DONNEES"])
APPC, V, M = D / "App", D / ".versions", D / ".maj"
for d in (D, V, M):
    d.mkdir(parents=True, exist_ok=True)
JOURNAL = D / ".journal.txt"
URL = f"http://127.0.0.1:{PORT}"


def dit(msg):
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")


def ouvrir():
    if OUVRIR != "true":
        webbrowser.open(URL)


def statut(chemin="/api/state"):
    """Code HTTP, ou 0 si rien ne repond."""
    try:
        with urllib.request.urlopen(URL + chemin, timeout=1) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:                                           # noqa: BLE001
        return 0


def version(d):
    try:
        return (Path(d) / "VERSION").read_text().strip() or "0"
    except OSError:
        return "0"


def cle(v):
    return [int(x) if x.isdigit() else 0 for x in str(v).split(".")]


def lancer(args, **k):
    return subprocess.Popen([PY, "-E", "-s", "-B", *map(str, args)], env=env,
                            creationflags=SANS_FENETRE, **k)


def garde_ok():
    """Plus de code d'accès : l'app ne contacte aucun serveur."""
    return True


def installer(source, copier=False):
    """Remplace le code actif. L'ancien est GARDE entier, modifications
    comprises : c'est lui qu'on remet si le neuf ne demarre pas."""
    shutil.rmtree(V / "precedente", ignore_errors=True)
    if APPC.exists():
        shutil.move(str(APPC), str(V / "precedente"))
    if copier:
        shutil.copytree(source, APPC)
    else:
        shutil.move(str(source), str(APPC))
    (APPC / ".essai").touch()
    dit(f"installe {version(APPC)}")


def main():
    # Deja ouvert (le plateau, ou la porte) : on montre la fenetre.
    if statut():
        ouvrir()
        return 0
    if not (APPC / "server.py").exists():
        shutil.copytree(R / "app", APPC)
        dit(f"premiere installation {version(APPC)}")
    elif cle(version(R / "app")) > cle(version(APPC)):
        installer(R / "app", copier=True)

    premiere = True
    while True:
        prete = M / "prete.json"
        if prete.exists():
            try:
                neuf = json.loads(prete.read_text()).get("dossier", "")
            except ValueError:
                neuf = ""
            prete.unlink()
            if neuf and (Path(neuf) / "server.py").exists():
                installer(neuf)

        journal = open(JOURNAL, "a", encoding="utf-8")
        serveur = lancer([APPC / "server.py"], stdout=journal, stderr=subprocess.STDOUT)
        fini = threading.Event()

        def guetteur(ouvrir_fenetre):
            for _ in range(240):
                if fini.is_set():
                    return
                if statut() == 200:
                    try:
                        (APPC / ".essai").unlink()
                    except OSError:
                        pass
                    if ouvrir_fenetre:
                        ouvrir()
                    return
                time.sleep(0.5)

        def veille():
            pas = float(env.get("PLATEAU_VEILLE") or 43200)
            while not fini.wait(pas):
                if not garde_ok():
                    serveur.terminate()
                    return

        threading.Thread(target=guetteur, args=(premiere,), daemon=True).start()
        threading.Thread(target=veille, daemon=True).start()
        try:
            code = serveur.wait()
        except KeyboardInterrupt:
            serveur.terminate()
            return 0
        fini.set()
        journal.close()
        premiere = False

        if (APPC / ".essai").exists() and (V / "precedente").exists():
            v = version(APPC)
            dit(f"la version {v} ne demarre pas (code {code}) — retour a la precedente")
            shutil.rmtree(V / "cassee", ignore_errors=True)
            shutil.move(str(APPC), str(V / "cassee"))
            shutil.move(str(V / "precedente"), str(APPC))
            try:
                (APPC / ".essai").unlink()
            except OSError:
                pass
            (M / "refusee").write_text(v)
            continue
        if code == 3:
            continue
        if not garde_ok():
            continue
        return 0


if __name__ == "__main__":
    sys.exit(main())
