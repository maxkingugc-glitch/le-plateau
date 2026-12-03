#!/usr/bin/env python3
"""Mises à jour SANS que l'app appelle personne : tu regardes ce qui change, puis tu acceptes.

  maj-diff.py              récupère le dépôt d'origine (git fetch upstream) et dit s'il y a du neuf,
                           fichier par fichier, avec les NOUVELLES adresses Internet et les appels
                           système / réseau ajoutés (ce qu'il faut relire avant d'accepter)
  maj-diff.py --appliquer  fusionne la nouvelle version dans app/ : un fichier que tu n'as pas
                           touché est remplacé, un fichier que tu as modifié est fusionné à trois
                           (git merge-file) ; un conflit est laissé avec ses marques <<<<<<<
         --vers DOSSIER    applique dans DOSSIER au lieu de app/ (essai à blanc)
         --ref REF         compare avec REF (défaut : upstream/main)

Après --appliquer : relis `git diff`, puis `paquet/installer.sh` (déploie et relance), puis commit.
Le dépôt d'origine publie l'app sous forme de zip : la base de la fusion est le zip de la version
notée dans paquet/UPSTREAM_BASE (« <commit> <version> »).
"""
import difflib
import io
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APP = REPO / "app"
BASE_FILE = REPO / "paquet" / "UPSTREAM_BASE"
NOTRES = {"reseau.py", "claude_shim.py", "outils.py", "web/outils.html", "VERSION", ".empreintes.json", "reseau-bloques.txt"}  # à nous, ou recalculés
GARDES = [("chemins.py", "import reseau"), ("maj.py", 'return ""'),
          ("server.py", "outils.validation_requise"), ("ia.py", "PLATEAU_CLAUDE")]
RISQUES = re.compile(r"urllib|socket|subprocess|os\.system|eval\(|exec\(|base64|requests|http\.client|"
                     r"webbrowser|ctypes|pickle|marshal|__import__", re.I)
URL = re.compile(r"https?://([A-Za-z0-9.-]+)")


def git(*a, brut=False):
    r = subprocess.run(["git", "-C", str(REPO), *a], capture_output=True)
    if r.returncode:
        sys.exit(f"git {' '.join(a)} : {r.stderr.decode().strip()}")
    return r.stdout if brut else r.stdout.decode()


def zip_a(ref, version=None):
    """(version, {chemin: octets}) du zip publié à `ref`."""
    v = json.loads(git("show", f"{ref}:version.json"))
    nom = v["zip"]
    z = zipfile.ZipFile(io.BytesIO(git("show", f"{ref}:{nom}", brut=True)))
    return str(v["version"]), {i.filename: z.read(i) for i in z.infolist() if not i.is_dir()}


def fichiers_locaux(dossier):
    return {str(p.relative_to(dossier)): p.read_bytes() for p in dossier.rglob("*")
            if p.is_file() and "__pycache__" not in p.parts}


def texte(b):
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return None


def analyser(base, neuf, nous):
    ajout, modif, suppr = [], [], []
    for f in sorted(set(base) | set(neuf)):
        if f in NOTRES:
            continue
        if f not in base:
            ajout.append(f)
        elif f not in neuf:
            suppr.append(f)
        elif base[f] != neuf[f]:
            modif.append(f)
    return ajout, modif, suppr


def surveiller(base, neuf, fichiers):
    """Lignes ajoutées qui touchent au réseau / au système, et hôtes jamais vus."""
    vus = {h for b in base.values() if (t := texte(b)) for h in URL.findall(t)}
    alertes, hotes = [], set()
    for f in fichiers:
        t_new = texte(neuf[f])
        if t_new is None:
            continue
        t_old = texte(base.get(f, b"")) or ""
        for l in difflib.unified_diff(t_old.splitlines(), t_new.splitlines(), lineterm="", n=0):
            if not l.startswith("+") or l.startswith("+++"):
                continue
            for h in URL.findall(l):
                if h not in vus:
                    hotes.add(h)
            if RISQUES.search(l):
                alertes.append((f, l[1:].strip()[:150]))
    return sorted(hotes), alertes


def main():
    a = sys.argv[1:]
    ref = a[a.index("--ref") + 1] if "--ref" in a else "upstream/main"
    dest = Path(a[a.index("--vers") + 1]) if "--vers" in a else APP
    if "--ref" not in a:
        print("git fetch upstream …")
        git("fetch", "upstream")
    base_commit, base_v = BASE_FILE.read_text().split()
    v_old, base = zip_a(base_commit)
    v_new, neuf = zip_a(ref)
    if v_new == base_v:
        print(f"À jour : la version d'origine est toujours la {base_v}.")
        return
    nous = fichiers_locaux(dest)
    ajout, modif, suppr = analyser(base, neuf, nous)
    hotes, alertes = surveiller(base, neuf, ajout + modif)
    print(f"Version d'origine {base_v} -> {v_new} : {len(ajout)} ajouté(s), {len(modif)} modifié(s), {len(suppr)} supprimé(s)\n")
    for f in modif:
        etat = "propre" if nous.get(f) == base[f] else "fusion à trois (tu l'as modifié)"
        print(f"  M {f:28} {etat}")
    for f in ajout:
        print(f"  A {f}")
    for f in suppr:
        print(f"  D {f}")
    print("\nNouvelles adresses Internet dans le code d'origine :", ", ".join(hotes) or "aucune")
    print("Lignes ajoutées touchant réseau / système :" + ("" if alertes else " aucune"))
    for f, l in alertes[:40]:
        print(f"  {f}: {l}")
    if "--appliquer" not in a:
        print("\nRien n'est changé. Pour fusionner : maj-diff.py --appliquer")
        return

    conflits = []
    with tempfile.TemporaryDirectory() as tmp:
        for f in ajout + modif:
            cible = dest / f
            cible.parent.mkdir(parents=True, exist_ok=True)
            if f in ajout or nous.get(f) == base[f] or f not in nous:
                cible.write_bytes(neuf[f])
                continue
            if texte(nous[f]) is None:                       # binaire modifié des deux côtés : on garde le nôtre
                conflits.append(f); continue
            p_nous, p_base, p_neuf = (Path(tmp) / n for n in ("n", "b", "t"))
            p_nous.write_bytes(nous[f]); p_base.write_bytes(base[f]); p_neuf.write_bytes(neuf[f])
            r = subprocess.run(["git", "merge-file", "-p", "-L", "toi", "-L", f"origine {base_v}", "-L",
                                f"origine {v_new}", str(p_nous), str(p_base), str(p_neuf)], capture_output=True)
            cible.write_bytes(r.stdout)
            if r.returncode:
                conflits.append(f)
        for f in suppr:
            if nous.get(f) == base[f]:
                (dest / f).unlink(missing_ok=True)
    (dest / "VERSION").write_text(f"{v_new}.1\n")
    BASE_FILE.write_text(f"{git('rev-parse', ref).strip()} {v_new}\n") if dest == APP else None
    mauvais = []
    for p in dest.rglob("*.py"):
        if subprocess.run([sys.executable, "-m", "py_compile", str(p)], capture_output=True).returncode:
            mauvais.append(p.name)
    for p in dest.rglob("__pycache__"):
        subprocess.run(["rm", "-rf", str(p)])
    print("\nFusion faite.")
    for f in conflits:
        print(f"  CONFLIT à résoudre à la main : {f}")
    for f in mauvais:
        print(f"  ERREUR de syntaxe : {f}")
    for f, motif in GARDES:
        t = texte((dest / f).read_bytes()) if (dest / f).exists() else ""
        if motif not in (t or ""):
            print(f"  ATTENTION : une de tes protections a disparu de {f} (« {motif} » introuvable)")
    print("\nSuite : git diff, puis paquet/installer.sh")


if __name__ == "__main__":
    main()
