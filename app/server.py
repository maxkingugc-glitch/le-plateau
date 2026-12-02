#!/usr/bin/env python3
"""
Serveur web local du Video Remixer.
-----------------------------------
Aucune dependance: uniquement la bibliotheque standard de Python.

    python3 server.py

Puis ouvre http://127.0.0.1:8765 (le navigateur s'ouvre tout seul).

Le serveur n'ecoute que sur 127.0.0.1: rien n'est expose sur ton reseau
ni sur Internet. Les fichiers restent sur ta machine, dans series/.
"""

import collections
import email.message
import hashlib
import html
import io
import ipaddress
import json
import mimetypes
import os
import random
import re
import shutil
import tempfile
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, quote, unquote

import brief
import carte
# L'ATELIER DES TEMPLATES EST OPTIONNEL. Il n'a rien a voir avec le UGC
# (voir CLAUDE.md): c'est l'atelier du compte personnel. La copie qu'on
# donne a d'autres est fabriquee SANS `template.py`, et l'app doit alors
# tourner comme si l'onglet n'avait jamais existe — plutot que de garder
# deux versions du code, qui finiraient par diverger.
try:
    import template as tpl
except ImportError:                                     # pas dans cette copie
    tpl = None
import classement
import reddit
import detourage
import ia
import outils
import maj
import fonctionnalites
import monteur
import images_auto
import qualite
import calque
import remixer
import transcription
import publisher
import plateau
import portable
import telephone
import instagram

from chemins import CODE, DONNEES as ROOT, INSTALLEE    # voir chemins.py
SERIES_DIR = ROOT / "series"
CLIPS_DIR = ROOT / "clips"          # ou tu deposes tes rushes, un dossier par serie
OUTPUT_DIR = ROOT / "output"        # videos generees, un dossier par serie
WEB_DIR = CODE / "web"          # livre avec l'app, pas une donnee
AVATARS_DIR = ROOT / "avatars"   # photos de profil des comptes
FONDS_DIR = ROOT / "fonds"       # images de fond de la vue d'ensemble
# Pot commun de musiques, un sous-dossier par campagne. Dans `clips/`, la
# ou tu deposes deja tes rushes: c'est le dossier que tu ouvres dans le
# Finder et que Drive synchronise, donc une musique s'y depose comme un
# clip, sans passer par le navigateur. Prefixe `_` pour qu'il se range en
# tete et ne passe pas pour une serie — meme convention que
# `output/_TOUTES LES VIDEOS`.
MUSIQUES_DIR = CLIPS_DIR / "_MUSIQUES"
# Banques d'images declenchees par un mot, une par declencheur. Dans
# `clips/` comme les musiques: on y depose depuis le Finder ou Drive.
IMAGES_DIR = CLIPS_DIR / "_IMAGES"
BADGES_DIR = CLIPS_DIR / "_BADGES"
FOND_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif"}
MUSIQUE_MAX_BYTES = 200 * 1024 * 1024  # une capture d'ecran d'1 min pese ~30 Mo
AVATAR_MAX_BYTES = 25 * 1024 * 1024   # une photo brute d'iPhone fait 4-8 Mo
AVATAR_SIDE = 512                      # une pastille n'a pas besoin de plus
PORT = int(os.environ.get("REMIXER_PORT", "8765"))

JOBS = {}
JOBS_LOCK = threading.Lock()
QUEUE = []                       # file d'attente de generation multi-series
QUEUE_LOCK = threading.Lock()
QUEUE_STATE = {"running": False, "stop": False, "current": None}
# Series en cours de generation, quel que soit le declencheur (bouton d'une
# serie ou file d'attente). Deux generations simultanees sur la meme serie
# se marchaient dessus dans le dossier temporaire; le dossier est maintenant
# unique par execution, mais rien ne justifie de faire tourner deux rendus
# ffmpeg sur les memes clips en meme temps.
BUSY = set()
BUSY_LOCK = threading.Lock()


def claim_serie(cid):
    """Reserve une serie pour une generation. False si deja prise."""
    with BUSY_LOCK:
        if cid in BUSY:
            return False
        BUSY.add(cid)
        return True


def release_serie(cid):
    with BUSY_LOCK:
        BUSY.discard(cid)
ALL_OUTPUTS_DIRNAME = "_TOUTES LES VIDEOS"

SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


# ------------------------------------------------------------------
# Securite des chemins
# ------------------------------------------------------------------

def slugify(name, fallback="serie"):
    txt = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    txt = re.sub(r"[^a-zA-Z0-9]+", "-", txt).strip("-").lower()
    return (txt or fallback)[:40]


def safe_filename(name):
    """Garde un nom de fichier lisible mais inoffensif (pas de traversee)."""
    name = os.path.basename(unquote(name or ""))
    name = name.replace("\x00", "")
    name = re.sub(INTERDITS_FS, "_", name)
    name = re.sub(r"^\.+", "_", name)
    name = name.rstrip(". ")            # Windows refuse un nom finissant par . ou espace
    if name.split(".")[0].upper() in RESERVES_WIN:
        name = f"_{name}"
    return name[:120] or f"fichier-{uuid.uuid4().hex[:6]}"


def serie_path(cid):
    """Chemin d'une serie, ou None si l'id est invalide/inexistant."""
    if not cid or not SAFE_ID.match(cid):
        return None
    p = SERIES_DIR / cid
    if not (p / "serie.json").exists():
        return None
    return p


def within(base, target):
    """True si target est bien a l'interieur de base (anti path-traversal)."""
    try:
        base = os.path.realpath(str(base))
        target = os.path.realpath(str(target))
        return target == base or target.startswith(base + os.sep)
    except OSError:
        return False


# ------------------------------------------------------------------
# Persistance des series
# ------------------------------------------------------------------

def load_serie(cid):
    p = serie_path(cid)
    if not p:
        return None
    with open(p / "serie.json", encoding="utf-8") as f:
        brut = f.read()
    c = json.loads(brut)
    # Une serie montee sous Windows avant le correctif d'encodage : reparee
    # une fois, et reecrite (voir `plateau.demojibake`).
    if any(m in brut for m in plateau._MARQUES):
        propre = plateau.demojibake_tout(c)
        if propre != c:
            c = propre
            try:
                with open(p / "serie.json", "w", encoding="utf-8") as f:
                    json.dump(c, f, ensure_ascii=False, indent=1)
            except OSError:
                pass
    c["id"] = cid
    merged = dict(remixer.DEFAULT_SETTINGS)
    merged.update(c.get("settings", {}))
    c["settings"] = merged
    # Le pot commun de musiques de la campagne. Resolu ICI et pas dans le
    # moteur: le dossier porte le nom de la campagne, une donnee de la base
    # que remixer.py ne sait pas lire. `save_serie` le retire avant
    # d'ecrire — un chemin fige perimerait au premier renommage.
    if c.get("campaign_id"):
        d = musique_dir(c["campaign_id"])
        if d:
            c["music_camp_dir"] = str(d)
    # Meme raison pour les pastilles: le dossier porte le nom de la serie,
    # un chemin fige perimerait au premier renommage.
    b = badges_dir(c.get("name"))
    if b.is_dir():
        c["badges_dir"] = str(b)
    reprise_injecter(c)
    return c


# Fonctionnalité ajoutée : REPRENDRE UN PLAN DE LA VIDEO EXEMPLE (25/11 —
# « reprendre les images et les extraits de l'app qu'on voit dans la video
# exemple et les replacer tout seuls au meme moment »). Une categorie
# marquee `reprendre_exemple` ne tire pas un clip depose : elle prend la
# video exemple elle-meme (pleine qualite, pas l'extrait de 640), entre les
# bornes de SES plans. Elle est a sa place dans l'ordre des categories, donc
# au meme moment que dans l'exemple. Le fichier et les bornes sont resolus
# ICI et retires par `save_serie` (meme raison que `music_camp_dir` : un
# exemple remplace changerait les bornes).
def reprise_plage(c, slot):
    ia_ = c.get("ia") or {}
    bornes = ia_.get("plans") or []
    pl = [bornes[n - 1] for n in (slot.get("plans") or [])
          if isinstance(n, int) and 0 < n <= len(bornes) and bornes[n - 1]]
    if not pl or not ia_.get("exemple"):
        return None
    return [min(float(x[0]) for x in pl), max(float(x[1]) for x in pl)]


def reprise_injecter(c):
    ex = exemple_dir(c["id"]) / safe_filename(str((c.get("ia") or {}).get("exemple") or "x"))
    for s in c.get("slots") or []:
        if not s.get("reprendre_exemple"):
            continue
        pl = reprise_plage(c, s)
        if pl and ex.is_file():
            s["exemple_plage"] = pl
            s["exemple_src"] = str(ex)


def journal_depot(cid, quoi, nom, taille):
    """Une ligne par fichier recu, dans le journal du navigateur (le meme
    fichier : on lit la page et le serveur dans l'ordre)."""
    try:
        f = ROOT / ".journal-navigateur.txt"
        ligne = time.strftime("%Y-%m-%d %H:%M:%S ") + json.dumps(
            {"quoi": "recu", "serie": cid, "genre": quoi, "nom": str(nom)[:80],
             "octets": int(taille or 0)}, ensure_ascii=False)
        vieux = f.read_text("utf-8").splitlines()[-199:] if f.exists() else []
        f.write_text("\n".join(vieux + [ligne]) + "\n", "utf-8")
    except (OSError, ValueError):
        pass


def save_serie(c):
    p = SERIES_DIR / c["id"]
    p.mkdir(parents=True, exist_ok=True)
    Path(remixer.output_dir(p, c)).mkdir(parents=True, exist_ok=True)
    (p / "music").mkdir(exist_ok=True)
    (p / "thumbs").mkdir(exist_ok=True)
    (p / "slots").mkdir(exist_ok=True)
    for s in c["slots"]:
        (p / "slots" / s["id"]).mkdir(parents=True, exist_ok=True)
    # Champ calcule par `load_serie`, jamais une donnee de la serie: l'ecrire
    # figerait le nom d'une campagne qui peut etre renommee demain.
    c.pop("music_camp_dir", None)
    c.pop("badges_dir", None)
    # Ce que la personne a choisi ne se defait pas tout seul (VERROUS).
    verrous_poser(c)
    # Fonctionnalité ajoutée : calcules par `reprise_injecter`, jamais ecrits
    # — retires d'une COPIE : la serie en memoire peut encore generer.
    ecrit = dict(c, slots=[{k: v for k, v in s.items()
                            if k not in ("exemple_plage", "exemple_src")}
                           for s in c["slots"]])
    tmp = p / "serie.json.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ecrit, f, ensure_ascii=False, indent=2)
    os.replace(str(tmp), str(p / "serie.json"))
    return c


def list_series():
    if not SERIES_DIR.exists():
        return []
    out = []
    for d in sorted(SERIES_DIR.iterdir()):
        if not (d / "serie.json").exists():
            continue
        c = load_serie(d.name)
        if not c:
            continue
        pools = {s["id"]: remixer.slot_clips(d, s) for s in c["slots"]}
        clips = sum(len(v) for v in pools.values())
        depuis_clip = remixer.dernier_ajout(
            [p for s in c["slots"] if not s.get("off") for p in pools[s["id"]]])
        od = Path(remixer.output_dir(d, c))
        vids = sorted(od.glob("*.mp4"), key=lambda f: f.stat().st_mtime) \
            if od.exists() else []
        # Fenetre glissante de 24 h (et non « depuis minuit ») : quand on
        # genere le soir, un compteur remis a zero a minuit afficherait 0
        # alors que le lot vient d'etre produit.
        #
        # Le compte vient du JOURNAL, pas des fichiers: supprimer les
        # videos ne doit pas effacer le fait qu'on les a produites. Ce qui
        # doit retomber a zero quand on vide, c'est « pretes a poster »,
        # et celui-la compte les lignes du pipeline.
        since = time.time() - 86400
        last24 = plateau.generated_since(since, d.name)
        out.append({"id": c["id"], "name": c["name"], "slots": len(c["slots"]),
                    # Campagne de rattachement: c'est ce qui range la serie
                    # sous son deal dans la barre laterale et dans le graphe.
                    "campaign_id": c.get("campaign_id") or None,
                    "clips": clips, "outputs": len(vids), "last24": last24,
                    # Le son coupe se lit au niveau campagne: c'est la
                    # qu'on depose les musiques, et c'est la qu'il faut
                    # pouvoir dire quelles series les ignoreront.
                    "mute": 1 if c.get("settings", {}).get("mute") else 0,
                    "paused": 1 if c.get("paused") else 0,
                    # Range hors de la page « Projets » de l'editeur, et
                    # seulement la: la serie continue de tourner partout.
                    "archive": 1 if c.get("archive") else 0,
                    # La page « Projets » de l'editeur: le format se voit
                    # sur la carte, comme dans CapCut, sans ouvrir le projet.
                    "split": 1 if c.get("settings", {}).get("split") else 0,
                    # « Montage on the spot » : une prise par video.
                    "prise": 1 if prise_slot(c) else 0,
                    # Serie montee par l'IA sans video exemple : la page de
                    # la CAMPAGNE propose de la deposer (19/11 — le bouton
                    # n'existait que dans l'onglet Clips de la serie, et on
                    # ne le trouvait pas).
                    "sans_exemple": 1 if (c.get("ia") and not (c.get("ia") or {}).get("exemple")) else 0,
                    "editeur": 1 if (c.get("editor") or {}).get("actif") else 0,
                    # Couverture de secours de la carte « Projets »: le premier
                    # clip de la premiere categorie qui en a. Sans elle, un
                    # projet jamais exporte n'avait qu'un rectangle gris —
                    # et c'est justement le projet qu'on vient de commencer.
                    "apercu": next(({"slot": x["id"],
                                     "clip": os.path.basename(str(pools[x["id"]][0]))}
                                    for x in c["slots"]
                                    if not x.get("off") and pools.get(x["id"])), None),
                    "created": c.get("created") or "",
                    # Vignette de la derniere video: sert de couverture a la
                    # tuile dans la vue d'ensemble.
                    "cover": vids[-1].name if vids else "",
                    "last": vids[-1].stat().st_mtime if vids else 0,
                    # Usure de la recette, pour l'alerte de la file
                    # d'attente: une alerte qui ne vit que dans l'onglet
                    # d'une serie ne se voit qu'une fois qu'on y est entre,
                    # c'est-a-dire jamais quand on lance un lot.
                    # Envoi quotidien vers Buffer: le chiffre se decide en
                    # meme temps que les volumes du jour, donc il doit vivre
                    # dans la file et pas seulement au fond d'une serie.
                    "auto_jour": int(c.get("auto_jour") or 0),
                    "auto_demain": (int((c.get("auto_demain") or {}).get("n"))
                                    if isinstance(c.get("auto_demain"), dict)
                                    and (c.get("auto_demain") or {}).get("n") is not None
                                    else None),
                    "combinations": remixer.combination_count(d, c, pools),
                    # Depuis le dernier clip ajoute seulement: voir
                    # `serie_detail`. Deposer des clips remet le compteur a
                    # zero, c'est le geste qui rafraichit la serie.
                    "generated": (plateau.generated_since(depuis_clip, c["id"])
                                  if depuis_clip else plateau.generated_total(c["id"])),
                    # Le total de toujours voyage AUSSI dans la liste, pas
                    # seulement dans la fiche d'une serie. Sans lui, une
                    # serie dont le catalogue est deja bien entame avait
                    # l'air toute neuve dans la file des qu'on y deposait
                    # deux clips — et c'est justement la, au moment de
                    # choisir combien en lancer, qu'il faut le savoir.
                    "generated_total": plateau.generated_total(c["id"]),
                    "clips_at": depuis_clip,
                    "created": c.get("created", "")})
    out.sort(key=lambda x: x["created"], reverse=True)
    return out


def new_slot(name, path=None):
    s = {"id": f"s{uuid.uuid4().hex[:8]}", "name": name, "min": 1, "max": 1,
         "allow_zoom": True, "captions": []}
    if path:
        s["path"] = path
    return s


# Caracteres que Windows refuse dans un nom de fichier. On les retire
# partout, meme sur Mac: un dossier de clips cree ici doit pouvoir etre
# copie sur un PC, et une serie nommee « POV: ca marche? » faisait echouer
# la creation des dossiers cote Windows.
INTERDITS_FS = r'[/\\:\x00<>"|?*]+'

# Noms reserves par Windows, quelle que soit l'extension. Un dossier
# « CON » ou « AUX » est impossible a creer.
RESERVES_WIN = {"CON", "PRN", "AUX", "NUL",
                *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}


def folder_name(name, index=None):
    """Nom de dossier propre pour une categorie. Le prefixe numerique fixe
    l'ordre, car les categories sont lues par ordre alphabetique."""
    clean = re.sub(INTERDITS_FS, "-", str(name or "").strip()).strip(". ")
    clean = clean[:40] or "categorie"
    if clean.split(".")[0].upper() in RESERVES_WIN:
        clean = f"_{clean}"
    return f"{index}-{clean}" if index else clean


def make_output_folder(name):
    """Cree output/<Serie>/ et renvoie son chemin.

    Le dossier est NEUF, jamais repris: deux series au meme nom (une par
    campagne dupliquee) partageaient output/<Nom>/, et supprimer l'une
    effacait les videos de l'autre. Meme numerotation que les dossiers de
    clips (« Nom 2 », « Nom 3 »). Un dossier encore reclame par une serie
    compte comme pris meme s'il a disparu du disque: elle le recreerait a
    la prochaine generation."""
    OUTPUT_DIR.mkdir(exist_ok=True)
    pris = set()
    for d in sorted(SERIES_DIR.iterdir()) if SERIES_DIR.exists() else []:
        try:
            with open(d / "serie.json", encoding="utf-8") as f:
                od = json.load(f).get("output_dir")
        except (OSError, ValueError):
            continue
        if od:
            pris.add(os.path.realpath(od))
    base = OUTPUT_DIR / folder_name(name)
    d, i = base, 2
    while d.exists() or os.path.realpath(str(d)) in pris:
        d = OUTPUT_DIR / f"{base.name} {i}"
        i += 1
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def series_sharing_output(cid, od):
    """Les AUTRES series dont le dossier de sortie est `od`.

    Les series creees avant que make_output_folder ne numerote peuvent
    encore partager le leur: c'est la qu'un rmtree effacerait les videos
    d'une serie qu'on n'a pas touchee."""
    cible = os.path.realpath(str(od))
    return [c_id for c_id, _nom, d in serie_output_dirs()
            if c_id != cid and os.path.realpath(str(d)) == cible]


def own_outputs(cid, od):
    """Les .mp4 de `od` que la serie `cid` a produits, d'apres le pipeline.

    Un fichier qu'aucune ligne ne rattache a cette serie reste en place:
    dans un dossier partage, on ne sait pas a qui il est, et le garder
    ne coute qu'un peu de disque."""
    a_elle = set()
    try:
        a_elle = {os.path.realpath(p) for p in plateau.series_video_paths(cid)}
    except Exception:                                       # noqa: BLE001
        pass
    if not od.exists():
        return []
    return [f for f in od.glob("*.mp4") if os.path.realpath(str(f)) in a_elle]


def make_serie_folders(name, categories):
    """Cree clips/<serie>/<n-categorie>/ et renvoie (racine, sous-dossiers).

    C'est ce qui permet de creer une serie dans l'app et d'avoir tout de
    suite les dossiers ou glisser ses rushes."""
    CLIPS_DIR.mkdir(exist_ok=True)
    base = CLIPS_DIR / folder_name(name)
    if base.exists():
        i = 2
        while (CLIPS_DIR / f"{base.name} {i}").exists():
            i += 1
        base = CLIPS_DIR / f"{base.name} {i}"
    base.mkdir(parents=True)

    subs = []
    for i, cat in enumerate(categories, 1):
        d = base / folder_name(cat, i)
        d.mkdir(exist_ok=True)
        subs.append((d.name, str(d)))
    return str(base), subs


def real_dir(raw):
    """Normalise un chemin saisi par l'utilisateur. None si ce n'est pas
    un dossier lisible. Accepte ~, les chemins relatifs au home et les
    URL file:// que macOS met dans le presse-papier."""
    if not raw:
        return None
    raw = str(raw).strip().strip('"').strip("'")
    if raw.startswith("file://"):
        raw = unquote(raw[7:])
    p = Path(os.path.expanduser(raw))
    try:
        p = p.resolve()
    except OSError:
        return None
    return str(p) if p.is_dir() and os.access(str(p), os.R_OK) else None


def home_shortcuts():
    """Raccourcis proposes dans le sélecteur de dossier."""
    home = Path.home()
    cands = [("Bureau", home / "Desktop"), ("Documents", home / "Documents"),
             ("Téléchargements", home / "Downloads"), ("Films", home / "Movies"),
             ("Dossier personnel", home)]
    cloud = home / "Library" / "CloudStorage"
    if cloud.is_dir():
        for d in sorted(cloud.iterdir()):
            if d.is_dir():
                label = d.name.split("-")[0]
                cands.append((f"{label} — {d.name.split('-', 1)[-1]}", d))
    for legacy in (home / "Google Drive", home / "Dropbox"):
        if legacy.is_dir():
            cands.append((legacy.name, legacy))
    return [{"name": n, "path": str(p)} for n, p in cands if p.is_dir()]


def find_source_clip(cid, filename):
    """Retrouve le chemin reel d'un clip a partir de son nom, toutes
    categories confondues. Sert aux vignettes des dossiers lies."""
    c = load_serie(cid)
    if not c:
        return None
    d = SERIES_DIR / cid
    for s in c["slots"]:
        # `_all`: un clip masque garde sa vignette, sinon il disparaitrait
        # de la grille au lieu d'y apparaitre grise.
        for p in remixer.slot_clips_all(d, s):
            if Path(p).name == filename:
                return p
    return None


# Les VIDEOS DE REFERENCE citees dans le brief de la campagne (« content
# formats » avec un lien TikTok, Reels, YouTube…). Une serie montee sur le
# brief seul n'a pas de video exemple : ce sont elles qu'on veut regarder
# avant de filmer, juste sous le dossier lie (19/11). Lues dans le BRUT du
# brief range — le meme texte que Notion, une page web ou un collage.
REF_VIDEO = re.compile(
    r"https?://(?:www\.|m\.|vm\.|vt\.)?(?:tiktok\.com|instagram\.com|youtube\.com|youtu\.be|"
    r"vimeo\.com|loom\.com|drive\.google\.com|x\.com|twitter\.com)/[^\s)\]>\"']+", re.I)


def references_du_brief(camp_id):
    camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
    if not camp or not camp.get("brief_json"):
        return []
    try:
        b = json.loads(camp["brief_json"])
    except ValueError:
        return []
    out = []
    for ligne in b.get("brut") or []:
        texte = ligne[1] if isinstance(ligne, (list, tuple)) else str(ligne)
        for u in REF_VIDEO.findall(texte):
            u = u.rstrip(".,;:")
            if u not in [x["url"] for x in out]:
                # Le texte de la ligne, sans le lien : c'est souvent le nom
                # du format (« Hook POV — https://… »).
                lib = re.sub(r"\s*\(?https?://\S+\)?", "", texte).strip(" -—:·()")[:90]
                out.append({"url": u, "texte": lib})
    return out[:30]


def serie_detail(cid):
    c = load_serie(cid)
    if not c:
        return None
    d = SERIES_DIR / cid
    # Toutes les mesures sont lancees d'un coup et en parallele: en serie,
    # une serie de 80 clips mettait ~7 s a s'ouvrir apres un redemarrage.
    per_slot = {s["id"]: remixer.slot_clips_all(d, s) for s in c["slots"]}
    outs_paths = []
    od0 = Path(remixer.output_dir(d, c))
    if od0.exists():
        outs_paths = [str(f) for f in od0.glob("*.mp4")]
    measured = remixer.probe_many(
        [p for ps in per_slot.values() for p in ps] + outs_paths)

    for s in c["slots"]:
        s["linked"] = bool(s.get("path"))
        # Un dossier lie SOUS clips/ est a nous : on peut y supprimer un clip.
        s["retirable"] = not s.get("path") or within(CLIPS_DIR, Path(s["path"]))
        s["missing"] = bool(s.get("path")) and not Path(s["path"]).is_dir()
        hidden = remixer.slot_hidden(s)
        s["clips"] = [{"name": Path(p).name,
                       "duration": round(measured[p][0], 1),
                       "audio": measured[p][1],
                       "hidden": Path(p).name in hidden}
                      for p in per_slot[s["id"]]]
        # Ce que le tirage verra vraiment. L'interface s'en sert pour
        # avertir qu'une categorie n'a plus rien a donner.
        s["usable"] = sum(1 for c2 in s["clips"] if not c2["hidden"])
        # La decoupe de chaque clip (outil de coupe) : la vignette la montre.
        pc = s.get("par_clip") or {}
        for c2 in s["clips"]:
            r = pc.get(c2["name"]) if isinstance(pc.get(c2["name"]), dict) else None
            if r and (r.get("debut") or r.get("fin")):
                c2["debut"] = round(_nombre(r.get("debut")), 2)
                c2["fin"] = round(_nombre(r.get("fin")), 2)     # 0 = jusqu'au bout
    # Serie parlee: le niveau de chaque clip et ce qu'il recevra en plus.
    # Le gain n'est connu que pour un clip deja ecoute par whisper: la
    # transcription se fait a la generation, pas a l'ouverture de la serie.
    # `voix`: True = on y parle, False = bruit seul, None = pas encore ecoute.
    if c.get("settings", {}).get("parle"):
        tous = [p for ps in per_slot.values() for p in ps]
        niv = remixer.sonie_many(tous)
        ecoute = {p: transcription.en_cache(p) for p in tous}
        actifs = [niv[p] for s in c["slots"] if not s.get("off")
                  for p in per_slot[s["id"]]
                  if Path(p).name not in remixer.slot_hidden(s) and ecoute[p]]
        cible = remixer.sonie_cible(actifs)
        c["sonie_cible"] = cible
        for s in c["slots"]:
            for clip, p in zip(s["clips"], per_slot[s["id"]]):
                clip["lufs"] = None if niv[p] is None else round(niv[p], 1)
                clip["voix"] = None if ecoute[p] is None else bool(ecoute[p])
                # Ce qui sera affiche en sous-titres, pour le voir avant de generer.
                clip["texte"] = " ".join(m[0] for m in (ecoute[p] or []))
                clip["gain"] = remixer.sonie_gain(niv[p], cible) if ecoute[p] else 0.0
    for r in c.get("images_regles") or []:
        dossier = r.get("dossier") or str(images_dir(c.get("name"), r.get("mot")))
        r["dossier"] = dossier
        r["images"] = len(remixer.list_media(dossier, remixer.IMAGE_EXTS))
    c["music"] = [Path(p).name for p in remixer.music_files(d, c)]
    try:
        c["obstacles"] = serie_obstacles(cid, c, per_slot)
    except Exception:                                           # noqa: BLE001
        c["obstacles"] = []
    c["choix_liste"] = choix_liste(c)
    c["references"] = references_du_brief(c.get("campaign_id"))
    c["voix_ok"] = transcription.disponible()
    c["incrust_ok"] = detourage.disponible()
    c["music_linked"] = bool(c.get("music_dir"))
    od = Path(remixer.output_dir(d, c))
    outs = sorted(od.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if od.exists() else []
    c["output_dir"] = str(od)
    c["outputs"] = [{"name": p.name, "size": p.stat().st_size,
                     "duration": round(measured.get(str(p), (0.0, False))[0], 1)}
                    for p in outs]
    c["combinations"] = remixer.combination_count(d, c)
    # Les clips deposes en vrac, pas encore ranges par le tri.
    vd = vrac_dir(cid)
    c["vrac"] = [Path(x).name for x in remixer.list_media(str(vd), remixer.VIDEO_EXTS)] \
        if vd.is_dir() else []
    # Usure de la recette: combien de videos sont deja sorties de ce meme
    # pot de clips, et depuis quand aucun clip n'y a ete ajoute. Sert a
    # avertir avant que les montages se repetent. On ne compte que les
    # clips que le tirage voit vraiment — un clip masque ou une categorie
    # mise de cote ne rafraichit rien.
    tires = [p2 for s2 in c["slots"] if not s2.get("off")
             for p2 in per_slot[s2["id"]]
             if Path(p2).name not in remixer.slot_hidden(s2)]
    c["clips_at"] = remixer.dernier_ajout(tires)
    # On ne compte QUE les videos faites depuis le dernier clip ajoute: une
    # video montee avant qu'un clip n'existe n'a pas pu consommer les
    # combinaisons qu'il apporte. Deposer des clips remet donc le
    # pourcentage a zero, ce qui est le geste exact qui rafraichit une
    # serie. `generated_total` reste pour le total de toujours.
    c["generated"] = (plateau.generated_since(c["clips_at"], cid)
                      if c["clips_at"] else plateau.generated_total(cid))
    c["generated_total"] = plateau.generated_total(cid)
    with JOBS_LOCK:
        c["job"] = next((dict(j) for j in JOBS.values()
                         if j["serie"] == cid and j["status"] == "running"), None)
    # UNE PRISE PAR VIDEO : ou en est chaque prise deposee. Calcule, jamais
    # ecrit — `prises_faites` seul est une donnee de la serie.
    psl = prise_slot(c)
    if psl:
        faites = c.get("prises_faites") or {}
        dehors = {o["name"] for o in c["outputs"]}
        attente = {Path(x).name for x in prises_attente(cid, c)}
        liste = []
        for x in remixer.slot_clips(d, psl):
            nom = Path(str(x)).name
            jete = ((psl.get("par_clip") or {}).get(nom) or {}).get("jete")
            liste.append({"clip": nom, "attente": nom in attente,
                          # Video supprimee depuis : on le dit, la prise
                          # ne redevient pas « en attente » toute seule.
                          "video": faites.get(nom) if faites.get(nom) in dehors else "",
                          "retire": [str(j[2]) for j in jete if len(j) > 2] if jete else [],
                          "ecoutee": jete is not None})
        # Le FORMAT de chaque prise (voir `format_neuf`) et le controle de
        # Claude, en court.
        noms_f = {f["id"]: f["nom"] for f in formats_liste(cid, c)}
        noms_f[c.get("format_id") or ""] = c.get("format_nom") or "format actuel"
        ctl = c.get("prises_controle") or {}
        for x in liste:
            fid = (c.get("prises_format") or {}).get(x["clip"])
            x["format"] = noms_f.get(fid, "") if fid else ""
            x["format_actuel"] = not fid or fid == c.get("format_id")
            k = ctl.get(x["clip"]) or {}
            if k:
                x["controle"] = {"texte": k.get("texte") or "", "faits": k.get("faits") or []}
            src = next((q for q in remixer.slot_clips(d, psl) if Path(str(q)).name == x["clip"]), None)
            fi = images_auto.fiche(d, src) if src else None
            if fi:
                x["images_auto"] = [{"sujet": i.get("sujet"), "fichier": i.get("fichier"),
                                     "off": bool(i.get("off")), "debut": i.get("debut")}
                                    for i in fi.get("images") or []]
        c["prise_slot"] = psl["id"]
        c["prises_liste"] = liste
        c["formats"] = formats_liste(cid, c)
        c["format_prepare"] = bool(FORMAT_EN_COURS.get(cid))
        c["controle"] = c.get("controle", True) is not False
    c["images_auto"] = bool(int((c.get("settings") or {}).get("images_auto", 1) or 0))
    # Le calque de l'exemple, en court : ni les mots ni les mesures.
    cq = c.pop("calque", None)
    if isinstance(cq, dict):
        c["calque"] = {"elements": [{"id": e.get("id"), "nom": e.get("nom"), "off": bool(e.get("off")),
                                     "vignette": e.get("vignette") or "",
                                     "t0": e.get("t0"), "t1": e.get("t1"),
                                     "texte_nous": e.get("texte_nous") or "",
                                     # Fonctionnalité ajoutée : remplace par un fichier a nous.
                                     "remplace": bool(e.get("remplace")),
                                     "nature": e.get("nature") or ""}
                                    for e in cq.get("elements") or []],
                       "inconnus": cq.get("inconnus") or [], "erreur": cq.get("erreur") or ""}
    # INSTAGRAM EN DIRECT : le compte de la campagne est-il branche, et ou
    # en est chaque video qu'on y a envoyee. C'est ce qui pose le bouton
    # « Publier » sur une prise (« je check et je clique publie »).
    cam = serie_campaign_id(cid)
    ig = instagram.pseudo((plateau.campaign(int(cam)) or {}).get("ig_handle")) if cam else ""
    if ig and instagram.compte(ig):
        c["insta_compte"] = ig
        pub = load_published()

        def insta(nom):
            r = pub.get(nom) or {}
            if not isinstance(r, dict) or not r.get("direct"):
                return None
            return {"etat": ("publie" if r.get("status") == "posted"
                             else "erreur" if r.get("status") == "error" else "file"),
                    "lien": r.get("lien") or "",
                    "erreur": r.get("erreur") or r.get("error") or ""}
        for o in c.get("outputs") or []:
            e = insta(o.get("name"))
            if e:
                o["insta"] = e
        for x in c.get("prises_liste") or []:
            e = insta(x.get("video")) if x.get("video") else None
            if e:
                x["insta"] = e
    return c


# ------------------------------------------------------------------
# Jobs de generation
# ------------------------------------------------------------------

def register_made(cid, made):
    """Inscrit dans le pipeline les videos qui viennent d'etre generees.

    C'est le pont entre le moteur et le niveau campagne: sans ca, il
    faudrait ressaisir a la main chaque video dans le calendrier. Une
    erreur ici ne doit jamais faire echouer une generation reussie — les
    fichiers sont sur le disque quoi qu'il arrive."""
    if not made:
        return 0
    c = load_serie(cid)
    if not c:
        return 0
    # remixer.generate() renvoie des NOMS de fichiers, pas des chemins:
    # on les resout contre le dossier de sortie de la serie, sinon la
    # video serait inscrite avec un chemin inutilisable.
    od = Path(remixer.output_dir(SERIES_DIR / cid, c))
    cam = serie_campaign_id(cid)
    n = 0
    for name in made:
        try:
            plateau.log_generation(cid, name)
            if plateau.register_output(od / name, cid, c.get("name", cid), cam):
                n += 1
        except Exception:                                   # noqa: BLE001
            pass
    return n


def backfill_outputs():
    """Inscrit les videos deja sur le disque mais absentes de la base.

    Sert une fois, a la fusion: les videos generees avant que le pipeline
    n'existe doivent apparaitre dans le calendrier comme les nouvelles.
    Reste utile ensuite si une generation se termine pendant un plantage.
    `register_output` ignore les chemins deja connus, donc relancer est
    sans effet."""
    n = 0
    for d in sorted(SERIES_DIR.iterdir()) if SERIES_DIR.exists() else []:
        if not (d / "serie.json").exists():
            continue
        c = load_serie(d.name)
        if not c:
            continue
        od = Path(remixer.output_dir(d, c))
        if not od.exists():
            continue
        cam = serie_campaign_id(d.name)
        for f in sorted(od.glob("*.mp4"), key=lambda x: x.stat().st_mtime):
            try:
                # Date du fichier et non maintenant: sinon un redemarrage
                # ferait remonter d'anciennes videos dans les « 24 h ».
                plateau.log_generation(d.name, f.name, f.stat().st_mtime)
                if plateau.register_output(f, d.name, c.get("name", d.name), cam):
                    n += 1
            except Exception:                                   # noqa: BLE001
                pass
    return n


# ------------------------------------------------------------------
# UNE PRISE = UNE VIDEO (22/11)
# ------------------------------------------------------------------
# Toute l'app repose sur le REMIX : des clips interchangeables, un tire au
# sort par categorie. Un talking head filme chaque jour ne se remixe pas —
# la prise d'aujourd'hui dit ce qu'elle dit et ne sert qu'une fois. Une
# serie marquee `prise` garde donc la meme recette (textes, sous-titres,
# musique, images par mot, plan de fin…) mais sa PREMIERE categorie ne
# tire rien : chaque clip depose y devient UNE video, une seule fois.
# `prises_faites` = {nom du clip: nom de la video}. Rien de neuf dans le
# moteur : la prise est imposee en masquant les autres clips le temps
# d'UNE generation, sur une copie de la serie qui n'est jamais ecrite.

def prise_slot(c):
    """La categorie qui recoit la prise : le premier plan du montage."""
    if not c.get("prise") or (c.get("settings") or {}).get("split"):
        return None
    return next((x for x in c.get("slots", [])
                 if not x.get("off") and not x.get("incrust") and not x.get("split_role")), None)


def prises_attente(cid, c):
    """Les prises pas encore montees, la plus ancienne d'abord."""
    sl = prise_slot(c)
    if not sl:
        return []
    faites = c.get("prises_faites") or {}
    clips = [str(x) for x in remixer.slot_clips(SERIES_DIR / cid, sl)
             if Path(str(x)).name not in faites]
    def age(x):
        try:
            return os.path.getmtime(x)
        except OSError:
            return 0.0
    return sorted(clips, key=age)


def _script_suivi(script, dits, seuil=0.55):
    """La prise dit-elle ce script ? Part des mots du script retrouves,
    dans l'ordre, dans ce qui est dit."""
    import difflib
    nrm = lambda w: re.sub(r"[^\w']+", "", str(w).lower())
    B = [x for x in (nrm(w) for w in (script or "").split()) if x]
    A = [x for x in (nrm(w) for w in dits) if x]
    if not A or not B:
        return False
    sm = difflib.SequenceMatcher(a=A, b=B, autojunk=False)
    return sum(m.size for m in sm.get_matching_blocks()) / len(B) >= seuil


def prise_nettoyer(src, script="", notes=""):
    """Les passages RATES d'une prise -> [[debut, fin, texte]] en secondes
    de l'image source (ce que lit `remixer.jete_du_clip`). Claude designe
    des MOTS ; la coupe tombe au milieu du blanc qui les separe des mots
    gardes, jamais au ras d'une syllabe."""
    dec = remixer.depart_audio(src)
    # `precis` : les mots dates par elan de parole (transcription refaite une
    # fois si elle datait d'avant) — c'est ce qui permet de couper juste.
    mots = [(w, x + dec, (y if y - x >= 0.08 else x + remixer.MOT_INCERTAIN) + dec)
            for w, x, y in transcription.mots(src, precis=True)]
    if len(mots) < 4:
        return []
    el = [(a + dec, b + dec) for a, b in (transcription.elans(src) or [])]
    # Le script n'aide que si c'est CELUI-LA qui est dit (27/11). « Ton
    # script » vient de la video exemple ; les prises de Rip Skit disent
    # chaque jour autre chose (« Pokemon fans… », un classement « S tier »)
    # et n'en couvraient que 19 % : annonce comme « ce que la video doit
    # dire », il poussait Claude a juger les phrases sur un texte qui n'est
    # pas le leur. Une prise qui suit son script en couvre bien plus de la
    # moitie, reprises comprises.
    if not _script_suivi(script, [w for w, _x, _y in mots]):
        script = ""
    plages = ia.reprises(mots, script, notes)
    # Garde-fou : une reponse qui retire presque tout n'est pas un
    # nettoyage, c'est une erreur de lecture — on ne touche a rien.
    retires = sum(a - de + 1 for de, a, _ in plages)
    if retires > 0.8 * len(mots):
        return []
    duree = remixer.probe(src)[0] or (mots[-1][2] + 1.0)
    jete = _jete_des_plages(mots, plages, el, duree)
    # LA REECOUTE (27/11, « ça laisse presque toutes les mauvaises prises ;
    # quand je te demande dans une convo d'enlever les flops, il faut que le
    # plateau fasse ça aussi, pour TOUTES les vidéos »). Ce que fait un
    # monteur : couper, REECOUTER le resultat, recouper ce qui a echappe.
    # Mesure sur IMG_9479 apres un premier passage : un faux depart reste en
    # tete (« A mighty honi »), « it boosts it boosts » en double — des bouts
    # que la premiere ecoute n'avait pas su transcrire. Deux tours au plus ;
    # une reecoute en panne ne casse rien, on garde le premier passage.
    for _tour in range(2):
        try:
            neufs = _prise_reecouter(src, jete, dec, duree, el, script, notes)
        except Exception as e:                                  # noqa: BLE001
            print(f"[prise] réécoute de {Path(src).name} : {e}", flush=True)
            break
        if not neufs:
            break
        jete = _jete_unir(jete + neufs)
        # Un begaiement d'un quart de seconde ne vaut pas une ecoute de plus.
        if sum(x[1] - x[0] for x in neufs) < 0.6:
            break
    return jete


def _jete_des_plages(mots, plages, el, duree):
    """Des plages de MOTS a retirer -> [[debut, fin, texte]] en secondes de
    l'image. La coupe tombe au milieu du blanc qui separe des mots gardes."""
    out = []
    for de, a, _pourquoi in plages:
        x, y = mots[de][1], mots[a][2]
        ja = 0.0 if de == 0 else (min(mots[de - 1][2], x) + x) / 2
        jb = duree if a == len(mots) - 1 else (min(y, mots[a + 1][1]) + mots[a + 1][1]) / 2
        # Une frontiere tombee DANS un elan, a moins de 0,25 s de son bord,
        # est une date approximative : elle va au bord, dans le blanc. Seule
        # une reprise enchainee sans respirer se coupe au milieu d'un elan.
        for ea, eb in el:
            if ea < ja < eb:
                ja = ea - 0.03 if ja - ea <= 0.25 else (eb + 0.03 if eb - ja <= 0.25 else ja)
            if ea < jb < eb:
                jb = ea - 0.03 if jb - ea <= 0.25 else (eb + 0.03 if eb - jb <= 0.25 else jb)
        txt = " ".join(w for w, _x, _y in mots[de:a + 1]).strip()
        if out and ja <= out[-1][1] + 0.02:
            out[-1] = [out[-1][0], round(max(out[-1][1], jb), 3), (out[-1][2] + " " + txt).strip()]
        elif jb > ja:
            out.append([round(ja, 3), round(jb, 3), txt])
    return out


def _jete_unir(jete):
    """Des passages rates qui se touchent ou se recouvrent n'en font qu'un."""
    out = []
    for a, b, t in sorted(([x[0], x[1], x[2] if len(x) > 2 else ""] for x in jete),
                          key=lambda x: x[0]):
        if out and a <= out[-1][1] + 0.02:
            out[-1] = [out[-1][0], round(max(out[-1][1], b), 3), (out[-1][2] + " " + t).strip()]
        else:
            out.append([round(a, 3), round(b, 3), t])
    return out


def _prise_reecouter(src, jete, dec, duree, el, script, notes):
    """Coupe le SON de la prise comme la video le sera, le reecoute morceau
    par morceau, et redemande a Claude ce qui reste de rate. -> des passages
    de plus, en secondes de l'image source ([] : c'est propre)."""
    cp = remixer.coupes_elans(src, "tous", [(x[0], x[1]) for x in jete], 0.0, duree, dec)
    if not cp:
        return []
    with tempfile.TemporaryDirectory() as tmp:
        wav = os.path.join(tmp, "coupe.wav")
        g = remixer.filtre_coupes("[0:a]", [(max(0.0, a - dec), max(0.0, b - dec)) for a, b in cp],
                                  "o", audio=True)
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(src), "-filter_complex", g,
                            "-map", "[o]", "-ac", "1", "-ar", "16000", wav], capture_output=True)
        if r.returncode != 0:
            return []
        m2, _el2 = transcription.entendre(wav)
    if len(m2) < 4:
        return []

    def source(t):
        """Un instant de la video coupee -> son instant dans la source."""
        c = 0.0
        for a, b in cp:
            if t <= c + (b - a) + 0.001:
                return a + max(0.0, t - c)
            c += b - a
        return cp[-1][1]

    coupe = [(w, x, y if y - x >= 0.08 else x + remixer.MOT_INCERTAIN) for w, x, y in m2]
    plages = ia.reprises(coupe, script, notes, verif=True)
    # Une reecoute qui retire la moitie de ce qui reste se trompe.
    if not plages or sum(a - de + 1 for de, a, _ in plages) > 0.5 * len(coupe):
        return []
    vrais = [(w, source(x), max(source(x), source(y))) for w, x, y in coupe]
    return _jete_des_plages(vrais, plages, el, duree)


def prise_corriger(c, sl, src, script):
    """Les mots que whisper a mal ENTENDUS dans la prise, corriges d'apres
    le script (« I can see why » ecrit « I can't see why » : le sous-titre
    disait le contraire de la voix). Seulement un mot contre un mot, qui
    se ressemblent, dans un texte qui est bien le meme : on corrige une
    oreille, on ne reecrit pas ce qui est dit. Range avec les corrections
    de l'editeur (`corr`, par mot de la source) ; une correction deja
    faite a la main n'est pas touchee. -> combien de mots corriges."""
    import difflib
    if not (script or "").strip():
        return 0
    nom, dec = Path(src).name, remixer.depart_audio(src)
    jete = remixer.jete_du_clip(sl, src)
    gardes = [(w, a) for w, a, _b in transcription.mots(src)
              if not any(ja <= a + dec + 0.03 < jb for ja, jb in jete)]
    nrm = lambda w: re.sub(r"[^\w']+", "", str(w).lower())
    prevus = script.split()
    A, B = [nrm(w) for w, _a in gardes], [nrm(w) for w in prevus]
    sm = difflib.SequenceMatcher(a=A, b=B, autojunk=False)
    if sm.ratio() < 0.6:
        return 0                           # ce n'est pas ce script-la qui est dit
    corr = c.setdefault("editor", {}).setdefault("captions", {}).setdefault("corr", {})
    n = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "replace" or i2 - i1 != j2 - j1:
            continue
        for k in range(i2 - i1):
            x, y = A[i1 + k], B[j1 + k]
            cle = f"{nom}|{gardes[i1 + k][1]:.2f}"
            if x and y and cle not in corr and difflib.SequenceMatcher(a=x, b=y).ratio() >= 0.6:
                corr[cle] = prevus[j1 + k].strip(".,;:!?…")
                n += 1
    return n


def prise_ecouter(cid, src):
    """Les reprises d'UNE prise, une seule fois (`jete` present, meme vide,
    veut dire « deja ecoutee »). Sorti de `monter_prises` (27/11) : l'essai
    du Monteur (monteur.py) passe par le meme chemin. -> la serie relue."""
    nom = Path(src).name
    c = load_serie(cid)
    sl = prise_slot(c) if c else None
    if not sl:
        return c
    regl = (sl.get("par_clip") or {}).get(nom) or {}
    if "jete" not in regl and ia.disponible()[0] and transcription.disponible():
        try:
            # Le script prevu : « Ton script » (tire de la video exemple,
            # corrige par la personne), sinon celui de la categorie —
            # Claude sait alors quelle version de chaque phrase est la
            # bonne. Il n'est donne que si la prise le suit (`_script_suivi`).
            se = c.get("script_exemple") or {}
            script = se.get("adapte") or se.get("original") or sl.get("script") or ""
            # Les regles de prise ET les consignes de la serie : « garde
            # mes hesitations » ecrit a la creation decide aussi des coupes.
            notes = "\n".join(x for x in ((c.get("prise_notes") or "").strip(),
                                           consignes_texte(c, titre=False)) if x)
            jete = prise_nettoyer(src, script, notes)
            c = load_serie(cid) or c
            sl = prise_slot(c)
            sl.setdefault("par_clip", {}).setdefault(nom, {})["jete"] = jete
            try:
                prise_corriger(c, sl, src, script)
            except Exception:                                   # noqa: BLE001
                pass
            save_serie(c)
        except Exception:                                       # noqa: BLE001
            pass
    return load_serie(cid) or c


def sortie_retrouver(cid, nom):
    """Une video de la serie qui n'est plus la ou `output_dir` le dit : la
    base sait ou elle a ete inscrite, sinon on la cherche par son nom dans
    les dossiers de sortie du plateau. -> chemin ou None."""
    try:
        for v in plateau.videos():
            f = Path(str(v.get("file_path") or ""))
            if f.name == nom and f.is_file() and (within(OUTPUT_DIR, f) or within(SERIES_DIR, f)):
                return f
    except Exception:                                           # noqa: BLE001
        pass
    for base in (OUTPUT_DIR, SERIES_DIR / cid):
        try:
            for f in base.glob(f"*/{nom}"):
                if f.is_file():
                    return f
            if (base / nom).is_file():
                return base / nom
        except OSError:
            pass
    return None


def prise_rates(cid, clip, ajouter=(), retirer=()):
    """Corrige a la main (ou par le controle de Claude) les passages rates
    d'une prise, en secondes de la PRISE (le fichier depose). `ajouter` :
    [(debut, fin, texte)] a retirer de la video ; `retirer` : [(debut,
    fin)] a GARDER finalement (ce qui chevauche est rendu). -> la liste."""
    c = load_serie(cid)
    sl = prise_slot(c) if c else None
    if not sl:
        raise ValueError("Cette série n'a pas de prise du jour")
    nom = safe_filename(clip)
    racine = Path(sl["path"]) if sl.get("path") else SERIES_DIR / cid / "slots" / sl["id"]
    src = racine / nom
    if not within(racine, src) or not src.is_file():
        raise FileNotFoundError("Prise introuvable")
    d = remixer.probe(str(src))[0] or 0.0
    regl = sl.setdefault("par_clip", {}).setdefault(nom, {})
    jete = [list(x) + [""] * (3 - len(x)) for x in regl.get("jete") or []]
    for x in retirer or []:
        try:
            a, b = float(x[0]), float(x[1])
        except (TypeError, ValueError, IndexError):
            continue
        reste = []
        for j in jete:
            if j[1] <= a or j[0] >= b:
                reste.append(j)
                continue
            if j[0] < a - 0.05:
                reste.append([j[0], a, j[2]])
            if j[1] > b + 0.05:
                reste.append([b, j[1], j[2]])
        jete = reste
    for x in ajouter or []:
        try:
            a, b = max(0.0, float(x[0])), min(d or 1e9, float(x[1]))
        except (TypeError, ValueError, IndexError):
            continue
        if b - a >= 0.05:
            jete.append([round(a, 3), round(b, 3), str(x[2] if len(x) > 2 else "")[:200]])
    regl["jete"] = _jete_unir(jete)
    save_serie(c)
    return regl["jete"]


# LES IMAGES AUTO (28/11, `images_auto.py`) : quelques petites images
# posees toutes seules sur ce qui est dit, cherchees sur le web par Claude.
# Une fois par clip ; `settings.images_auto` a 0 les eteint, et les
# consignes de la personne sont lues au moment de choisir.
IMAGES_AUTO_PAR_TOUR = 6        # clips cherches au plus par generation (serie repurposable)


def images_auto_actif(c):
    return bool(int((c.get("settings") or {}).get("images_auto", 1) or 0)) \
        and ia.disponible()[0] and transcription.disponible()


def images_auto_clip(cid, src, retires=(), progres=None, precis=False):
    """Cherche les images auto d'un clip de la serie (une seule fois).
    -> la fiche, ou None si rien a faire."""
    c = load_serie(cid)
    if not c or not images_auto_actif(c):
        return None
    d = SERIES_DIR / cid
    deja = images_auto.fiche(d, src)
    if deja is not None:
        return deja
    mots = transcription.mots(str(src), precis=precis) if precis else transcription.mots(str(src))
    mots = [m for m in mots if not any(h in str(m[0]).lower() for h in transcription._HALLUCINATIONS)]
    if len(mots) < 6:
        return images_auto.trouver(d, src, [], progres=progres)     # rien a illustrer : note-le
    contexte = ""
    camp = plateau.campaign(int(c["campaign_id"])) if str(c.get("campaign_id") or "").isdigit() else None
    if camp:
        contexte = "Campagne : " + str(camp.get("name") or "")
        try:
            fiche = camp_matiere(camp).get("fiche") or ""
            contexte += ("\n" + fiche[:2000]) if fiche else ""
        except Exception:                                       # noqa: BLE001
            pass
    consignes = "\n".join(x for x in ((c.get("prise_notes") or "").strip(),
                                       consignes_texte(c, titre=False)) if x)
    try:
        return images_auto.trouver(d, src, mots, contexte, consignes,
                                   [(float(x[0]), float(x[1])) for x in retires or []], progres)
    except ia.IAError as e:
        print(f"[images auto] {cid} {Path(str(src)).name} : {e}", flush=True)
        return None


def images_auto_serie(cid, c, progress=None, maxi=IMAGES_AUTO_PAR_TOUR):
    """Serie repurposable : les clips ou l'on parle qui n'ont pas encore
    leurs images auto, quelques-uns par generation."""
    if not images_auto_actif(c) or prise_slot(c):
        return
    d = SERIES_DIR / cid
    parle = bool((c.get("settings") or {}).get("parle"))
    a_faire = []
    for sl in c.get("slots") or []:
        if sl.get("off") or sl.get("split_role") in ("etape",) or not (sl.get("son") or parle) \
                or sl.get("sans_st"):
            continue
        for x in remixer.slot_clips(d, sl):
            if images_auto.fiche(d, x) is None and transcription.en_cache(str(x)):
                a_faire.append(x)
    for k, x in enumerate(a_faire[:maxi], 1):
        if progress:
            progress(0, 1, f"Images auto — clip {k}/{min(maxi, len(a_faire))}")
        images_auto_clip(cid, x, progres=(lambda m: progress(0, 1, "Images auto : " + m)) if progress else None)


def prise_monter_une(cid, c, nom, progress=None, stop_flag=None, sortie=None):
    """Monte UNE prise, imposee, dans son format. -> (noms, format)."""
    sl = prise_slot(c)
    base, fid = format_pour_prise(cid, c, nom)
    c2 = json.loads(json.dumps(base))
    for x in c2["slots"]:
        if x["id"] == sl["id"]:
            x["hidden"] = [Path(str(q)).name for q in remixer.slot_clips_all(SERIES_DIR / cid, x)
                           if Path(str(q)).name != nom]
            x["min"] = x["max"] = 1
    if sortie:
        c2["output_dir"] = str(sortie)
    return remixer.generate(SERIES_DIR / cid, c2, 1, progress=progress, stop_flag=stop_flag), fid


def controle_actif(c):
    """Le controle de Claude apres chaque prise : allume par defaut (« si
    c'est pas rapide, je prefere que ce soit long mais bien fait »), tant
    que Claude est la. `controle: false` sur la serie l'eteint."""
    return c.get("controle", True) is not False and ia.disponible()[0] and transcription.disponible()


def prise_controler(cid, nom, src, video, progress=None):
    """Claude controle la video montee d'une prise et corrige ; s'il a
    change quelque chose, la prise est REMONTEE et l'ancienne video part a
    la corbeille. -> le nom de la video finale (ou None : inchangee)."""
    c = load_serie(cid)
    od = Path(remixer.output_dir(SERIES_DIR / cid, c))
    vp = od / video
    if not vp.is_file():
        return None
    dit = (lambda m: progress(0, 1, "Claude vérifie : " + m)) if progress else (lambda m: None)
    try:
        r = monteur.controler(cid, c.get("name") or cid, nom, str(src), str(vp), dit)
    except RuntimeError as e:
        # Le monteur est deja pris (une conversation en cours) : la video
        # reste celle du montage, et on le dit sur la prise.
        r = {"reponse": f"Pas vérifiée : {e}", "faits": [], "photo": ""}
    c = load_serie(cid)
    c.setdefault("prises_controle", {})[nom] = {
        "texte": str(r.get("reponse") or "")[:1500], "faits": (r.get("faits") or [])[:20],
        "t": time.time(), "photo": r.get("photo") or ""}
    save_serie(c)
    if not r.get("faits"):
        return None
    dit("je remonte la vidéo avec les corrections…")
    out, fid = prise_monter_une(cid, c, nom, progress)
    if not out:
        return None
    c = load_serie(cid)
    c.setdefault("prises_faites", {})[nom] = out[0]
    if fid:
        c.setdefault("prises_format", {})[nom] = fid
    save_serie(c)
    try:
        portable.a_la_corbeille(vp, ROOT / "_corbeille" / safe_filename(c.get("name") or cid))
        (SERIES_DIR / cid / "thumbs" / (vp.name + ".jpg")).unlink(missing_ok=True)
    except Exception:                                           # noqa: BLE001
        pass
    return out[0]


def monter_prises(cid, c, count, progress=None, stop_flag=None):
    """Une video par prise en attente (au plus `count`). -> noms des videos."""
    format_attendre(cid, progress)
    c = load_serie(cid) or c
    attente = prises_attente(cid, c)[:max(0, int(count))]
    made, n = [], len(attente)
    # Une serie dont l'exemple n'a jamais ete lu pour son calque (elle date
    # d'avant) : on le lit une fois, avant la premiere prise.
    # (30/11) Une lecture qui a ECHOUE (coupure reseau sur CapCut Long to
    # Shorts) se refait aussi : avant, l'erreur restait notee et plus
    # aucune prise ne recevait les elements de l'exemple.
    rate = bool((c.get("calque") or {}).get("erreur")) and not (c.get("calque") or {}).get("elements")
    if attente and ("calque" not in c or rate) and ia.disponible()[0] \
            and exemple_dir(cid).is_dir() and any(exemple_dir(cid).glob("exemple.*")):
        try:
            calque_analyser(cid, (lambda m: progress(0, n, m)) if progress else None)
        except Exception as e:                                  # noqa: BLE001
            print(f"[calque] {cid} : {e}", flush=True)
            c = load_serie(cid) or c
            c["calque"] = {"elements": [], "erreur": str(e)[:200]}
            save_serie(c)
        c = load_serie(cid) or c
    for k, src in enumerate(attente, 1):
        if stop_flag and stop_flag():
            break
        nom = Path(src).name
        c = load_serie(cid) or c
        sl = prise_slot(c)
        if not sl:
            break
        # 1. Les reprises. Une seule fois par prise : `jete` present, meme
        #    vide, veut dire « deja ecoutee ». Sans Claude, ou s'il se
        #    trompe, la prise est montee quand meme — silences seulement.
        if progress and "jete" not in ((sl.get("par_clip") or {}).get(nom) or {}):
            progress(k - 1, n, f"Prise {k}/{n} — écoute et repère les reprises")
        c = prise_ecouter(cid, src) or c
        sl = prise_slot(c)
        # 1 bis. Les images auto (une fois par prise), choisies sur ce qui
        #    RESTE apres les coupes.
        if images_auto_actif(c) and images_auto.fiche(SERIES_DIR / cid, src) is None:
            try:
                jete = ((sl.get("par_clip") or {}).get(nom) or {}).get("jete") or []
                images_auto_clip(cid, src, jete, precis=True,
                                 progres=(lambda m, _k=k: progress(_k - 1, n, f"Prise {_k}/{n} — images : " + m))
                                 if progress else None)
            except Exception as e:                              # noqa: BLE001
                print(f"[images auto] {cid} {nom} : {e}", flush=True)
        # 2. Le montage, la prise imposee — dans SON format (celui de son
        #    premier montage), ou le courant pour une prise neuve.
        def pas(_done, _total, msg, _k=k):
            if progress:
                progress(_k - 1, n, f"Prise {_k}/{n} — " + str(msg).split(" — ", 1)[-1])
        out, fid = prise_monter_une(cid, c, nom, pas, stop_flag)
        if not out:
            continue
        c = load_serie(cid) or c
        c.setdefault("prises_faites", {})[nom] = out[0]
        if fid:
            c.setdefault("prises_format", {})[nom] = fid
        save_serie(c)
        # 3. LE CONTROLE DE CLAUDE (28/11) : il regarde et ecoute la video
        #    sortie a cote de l'exemple, corrige ce qui ne va pas (un rate
        #    reste, un mot mange, un element mal place) et on remonte.
        video = out[0]
        if (stop_flag is None or not stop_flag()) and controle_actif(c):
            try:
                video = prise_controler(cid, nom, src, video, pas) or video
            except Exception as e:                              # noqa: BLE001
                print(f"[controle] {cid} {nom} : {e}", flush=True)
        made.append(video)
        if progress:
            progress(k, n, f"Prise {k}/{n} montée")
    return made


# ------------------------------------------------------------------
# UN FORMAT PAR VIDEO (28/11)
# ------------------------------------------------------------------
# « Des fois tu reutilises tout le temps la meme video exemple. Mais la
# journee d'apres tu changes la video exemple, tu remets ton autre video,
# et ca te le refait. » Une serie « on the spot » n'a donc plus UN
# habillage pour toujours : elle a un FORMAT, tire de sa video exemple
# (le calque, la forme des sous-titres, les silences, le punch-in, la
# musique, « Ton script »). Changer d'exemple, c'est changer de format :
# - l'ancien est ARCHIVE (`series/<id>/formats/<fid>/` : ses fichiers et
#   `format.json`), on peut le reprendre d'un clic ;
# - l'habillage est REMIS A ZERO avant de lire le nouvel exemple — sans
#   ca, ce que l'ancien avait pose (une musique, des sous-titres en
#   majuscules, un texte fixe) restait sous le nouveau ;
# - chaque prise retient le format avec lequel elle a ete montee
#   (`prises_format`) : « Refaire » une prise d'hier la refait dans SON
#   format, pas dans celui d'aujourd'hui.
# Ce qui n'est PAS un format et ne bouge jamais : les consignes, les regles
# de prise, les mots corriges, les images par mot, la campagne.
# LES CHOIX DE LA PERSONNE (29/11, « quand il dit au monteur de mettre
# aucun sous-titre, le monteur en met quand meme ; quand il dit pas de son,
# le plateau en met quand meme — c'est pas normal qu'il respecte pas a la
# lettre ce qu'on dit »). Quatre chemins AUTOMATIQUES reecrivaient ce que
# la personne avait demande : une nouvelle video exemple (le format remis
# a zero, puis regle d'apres l'exemple), la relecture de l'exemple
# (`ia_reglages`, `ia_refaire`), le controle de Claude apres chaque prise,
# et les captions de la frise, que « plus de sous-titres » (parle false)
# laissait allumees. Un reglage change PAR LA PERSONNE — a l'ecran, au
# Monteur, au telephone — est donc retenu dans `choix` et REPOSE a chaque
# enregistrement (`save_serie`) et sur la copie qui monte une prise dans
# son ancien format : rien d'automatique ne peut le defaire. Seule la
# personne le change (elle redit autre chose, ou le × du choix).
# Les requetes automatiques portent `X-Plateau-Auto` (`interne(auto=True)`).
VERROUS = {
    "subtitle_cache": lambda v: "aucun sous-titre" if v else "avec sous-titres",
    "mute": lambda v: "pas de musique" if v else "avec musique",
    "sans_son": lambda v: "vidéo sans son" if v else "avec le son",
    "images_auto": lambda v: "images auto" if v else "pas d'images auto",
    "caption_size": lambda v: f"taille du texte {v}",
    "caption_style": lambda v: f"style du texte « {v} »",
    "subtitle_size": lambda v: f"taille des sous-titres {v}",
    "subtitle_maj": lambda v: "sous-titres en majuscules" if v else "sous-titres en minuscules",
    "subtitle_anim": lambda v: "sous-titres " + ({"": "sans animation", "fondu": "en fondu",
                                                   "glisse": "qui glissent"}.get(v, str(v))),
    "music_volume_max": lambda v: f"volume de la musique {v}",
}


def verrous_poser(c):
    """Remet sur `c` ce que la personne a choisi (en memoire)."""
    st = c.setdefault("settings", {})
    for k, v in (c.get("choix") or {}).items():
        if k in VERROUS:
            st[k] = v
            if k == "music_volume_max":
                st["music_volume_min"] = v
    return c


def verrous_noter(c, avant, apres):
    """Retient ce que la personne vient de changer (`avant` -> `apres`)."""
    for k in VERROUS:
        if k in apres and apres.get(k) != avant.get(k):
            c.setdefault("choix", {})[k] = apres[k]


def choix_liste(c):
    out = []
    for k, v in (c.get("choix") or {}).items():
        if k in VERROUS:
            try:
                out.append({"cle": k, "texte": VERROUS[k](v)})
            except Exception:                                   # noqa: BLE001
                pass
    return out


FORMAT_REGLAGES = ("caption_font", "caption_larg", "caption_outline", "caption_prob",
                   "caption_size", "caption_style", "music_volume_max", "music_volume_min",
                   "mute", "subtitle_anim", "subtitle_maj", "subtitle_size", "subtitle_y", "subtitle_cache",
                   "text_y", "text_x")
FORMAT_SLOT = ("captions", "text_pos", "silences", "zoom_anim", "transition",
               "transition_dur", "punch_in", "son")
FORMAT_EDITEUR = ("blocs",)
FORMAT_CAPTIONS = ("mots", "caption_size", "caption_larg", "text_y", "style")
# Le format d'une serie est en preparation (nouvel exemple lu par Claude) :
# une prise deposee pendant ce temps ATTEND qu'il soit pret, sinon elle se
# montait avec l'ancien (ou sans calque, lu en double).
FORMAT_EN_COURS = {}


def formats_dir(cid):
    return SERIES_DIR / cid / "formats"


def format_photo(c):
    """Ce qui fait le format de la serie, tel quel (sans les fichiers)."""
    st = c.get("settings") or {}
    sl = prise_slot(c) or {}
    ed = c.get("editor") or {}
    cap = ed.get("captions") or {}
    ia_ = c.get("ia") or {}
    return {"settings": {k: st[k] for k in FORMAT_REGLAGES if k in st},
            "slot": {k: sl[k] for k in FORMAT_SLOT if k in sl},
            "editor": {k: ed[k] for k in FORMAT_EDITEUR if k in ed},
            "captions": {k: cap[k] for k in FORMAT_CAPTIONS if k in cap},
            "calque": c.get("calque"), "script_exemple": c.get("script_exemple"),
            "ia": {k: ia_[k] for k in ("exemple", "exemple_url", "plans") if k in ia_},
            "volume_choisi": c.get("volume_choisi")}


def format_poser(c, ph, tout=True):
    """Remet le format `ph` sur la serie `c` (en memoire). `tout=False` :
    l'habillage seulement, pas l'exemple ni le script (une copie pour un
    montage)."""
    st = c.setdefault("settings", {})
    for k in FORMAT_REGLAGES:
        if k in (ph.get("settings") or {}):
            st[k] = ph["settings"][k]
        elif k in remixer.DEFAULT_SETTINGS:
            st[k] = remixer.DEFAULT_SETTINGS[k]
        else:
            st.pop(k, None)
    sl = prise_slot(c)
    if sl is not None:
        for k in FORMAT_SLOT:
            if k in (ph.get("slot") or {}):
                sl[k] = ph["slot"][k]
            elif k != "son":
                sl.pop(k, None)
        sl.setdefault("silences", "tous")
    ed = c.setdefault("editor", {})
    for k in FORMAT_EDITEUR:
        if k in (ph.get("editor") or {}):
            ed[k] = ph["editor"][k]
        else:
            ed.pop(k, None)
    cap = ed.setdefault("captions", {})
    for k in FORMAT_CAPTIONS:
        if k in (ph.get("captions") or {}):
            cap[k] = ph["captions"][k]
        else:
            cap.pop(k, None)
    if ph.get("calque"):
        c["calque"] = ph["calque"]
    else:
        c.pop("calque", None)
    if tout:
        if ph.get("script_exemple"):
            c["script_exemple"] = ph["script_exemple"]
        else:
            c.pop("script_exemple", None)
        ia_ = c.setdefault("ia", {})
        for k in ("exemple", "exemple_url", "plans"):
            if k in (ph.get("ia") or {}):
                ia_[k] = ph["ia"][k]
            else:
                ia_.pop(k, None)
        if ph.get("volume_choisi"):
            c["volume_choisi"] = ph["volume_choisi"]
    return c


def format_nom(c, t=None):
    """Le nom d'un format : le lien de son exemple, sinon le jour ou
    l'exemple a ete depose (celui du fichier pour une serie d'avant)."""
    # Les premiers mots dits dans l'exemple se reconnaissent mieux qu'une
    # date ou qu'une adresse (deux formats du meme jour avaient le meme nom).
    dit = " ".join(str((c.get("script_exemple") or {}).get("original") or "").split()[:7])
    if dit:
        return "« " + dit[:46] + " … »"
    u = (c.get("ia") or {}).get("exemple_url") or ""
    if u:
        return re.sub(r"^https?://(www\.)?", "", u)[:48]
    return "Exemple du " + time.strftime("%d/%m %H:%M", time.localtime(t or time.time()))


def format_sauver(cid):
    """Archive le format COURANT de la serie (s'il a un exemple), fichiers
    compris, sous son identifiant. -> l'identifiant, ou ''."""
    c = load_serie(cid)
    ed = exemple_dir(cid)
    if not c or not (c.get("ia") or {}).get("exemple") or not ed.is_dir():
        return ""
    fid = c.get("format_id") or uuid.uuid4().hex[:10]
    d = formats_dir(cid) / fid
    vieux = {}
    try:
        vieux = json.loads((d / "format.json").read_text("utf-8"))
    except (OSError, ValueError):
        pass
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    for f in ed.iterdir():
        if f.is_file():
            shutil.copy2(str(f), str(d / f.name))
    ph = format_photo(c)
    ex = next(iter(sorted(ed.glob("exemple.*"))), None)
    # Une image pour la carte « Formats deja utilises » (une video en
    # `preload=none` s'affiche noire).
    try:
        img = ia.image(ex, min(1.0, (ia.duree(ex) or 2.0) / 2)) if ex else None
        if img:
            (d / "vignette.jpg").write_bytes(img)
    except Exception:                                           # noqa: BLE001
        pass
    t_ex = ex.stat().st_mtime if ex else None
    nom = vieux.get("nom") or c.get("format_nom") or ""
    if not nom.startswith("«"):
        nom = format_nom(c, t_ex) if (c.get("script_exemple") or {}).get("original") else (nom or format_nom(c, t_ex))
    ph.update({"id": fid, "nom": nom,
               "t": vieux.get("t") or c.get("format_t") or t_ex or time.time(), "vu": time.time()})
    (d / "format.json").write_text(json.dumps(ph, ensure_ascii=False), "utf-8")
    if c.get("format_id") != fid or c.get("format_nom") != nom:
        c["format_id"], c["format_nom"] = fid, nom
        save_serie(c)
    return fid


def format_lire(cid, fid):
    if not re.match(r"^[0-9a-f]{10}$", str(fid or "")):
        return None
    try:
        return json.loads((formats_dir(cid) / fid / "format.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


def formats_liste(cid, c):
    """Les formats archives, le plus recent d'abord, sans le courant."""
    out = []
    d = formats_dir(cid)
    for f in sorted(d.glob("*/format.json")) if d.is_dir() else []:
        try:
            ph = json.loads(f.read_text("utf-8"))
        except (OSError, ValueError):
            continue
        if ph.get("id") == c.get("format_id"):
            continue
        ex = (ph.get("ia") or {}).get("exemple") or ""
        out.append({"id": ph.get("id"), "nom": ph.get("nom") or "", "t": ph.get("t") or 0,
                    "vignette": (f.parent / "vignette.jpg").is_file(),
                    "exemple": ex, "elements": len(((ph.get("calque") or {}).get("elements")) or []),
                    "script": bool((ph.get("script_exemple") or {}).get("adapte"))})
    out.sort(key=lambda x: -(x["t"] or 0))
    return out


def format_neuf(cid, fichier, url=""):
    """Un NOUVEL exemple : l'ancien format part aux archives, l'habillage
    est remis a zero, puis l'exemple est attache. Ce que Claude en tire
    vient ensuite (`/gabarit`)."""
    format_sauver(cid)
    c = load_serie(cid)
    format_poser(c, {})                       # habillage remis a zero
    c["format_id"] = uuid.uuid4().hex[:10]
    c["format_t"] = time.time()
    c.pop("format_nom", None)
    save_serie(c)
    ia_attacher_exemple(load_serie(cid), fichier, [], url)
    c = load_serie(cid)
    c["format_nom"] = format_nom(c)
    save_serie(c)


def format_reprendre(cid, fid):
    """Reprendre un format archive : le courant est archive a son tour."""
    ph = format_lire(cid, fid)
    if not ph:
        raise FileNotFoundError("Ce format n'existe plus")
    if FORMAT_EN_COURS.get(cid):
        raise ValueError("Un format est en préparation — attends qu'il soit prêt")
    format_sauver(cid)
    ed = exemple_dir(cid)
    if ed.is_dir():
        shutil.rmtree(ed, ignore_errors=True)
    ed.mkdir(parents=True, exist_ok=True)
    for f in (formats_dir(cid) / fid).iterdir():
        if f.is_file() and f.name != "format.json":
            shutil.copy2(str(f), str(ed / f.name))
    c = load_serie(cid)
    format_poser(c, ph)
    c["format_id"], c["format_t"], c["format_nom"] = fid, ph.get("t") or time.time(), ph.get("nom") or ""
    save_serie(c)


def format_oublier(cid, fid):
    if not format_lire(cid, fid):
        raise FileNotFoundError("Ce format n'existe plus")
    shutil.rmtree(formats_dir(cid) / fid, ignore_errors=True)


def format_pour_prise(cid, c, nom):
    """La copie de serie qui monte la prise `nom` dans SON format : celui
    avec lequel elle a ete montee la premiere fois, s'il n'est plus le
    courant. -> (copie ou c, identifiant du format)."""
    fid = (c.get("prises_format") or {}).get(nom)
    if not fid or fid == c.get("format_id"):
        return c, c.get("format_id") or ""
    ph = format_lire(cid, fid)
    if not ph:
        return c, c.get("format_id") or ""
    c2 = json.loads(json.dumps(c))
    format_poser(c2, ph, tout=False)
    verrous_poser(c2)
    c2["calque_dir"] = str(formats_dir(cid) / fid)
    return c2, fid


def format_attendre(cid, progress=None):
    """Une prise ne se monte pas pendant que son format se prepare."""
    t0 = time.time()
    while FORMAT_EN_COURS.get(cid) and time.time() - t0 < 20 * 60:
        if progress:
            progress(0, 1, "J'attends que le nouveau format soit prêt (Claude lit l'exemple)…")
        time.sleep(2)


# Ce que Claude doit faire d'une video exemple et des precisions quand la
# serie est en montage on the spot. Une lecture « plan par plan » ferait
# une categorie par jump cut de l'exemple : ici la prise entiere est UNE
# categorie, et l'exemple ne sert qu'a regler l'habillage.
GABARIT_DEMANDE = """Cette série est en MONTAGE ON THE SPOT : chaque jour, une prise de talking head filmée d'une traite est déposée dans la PREMIÈRE catégorie et sort en UNE vidéo. Le plateau retire déjà tout seul les phrases recommencées. Règle le montage de la série pour que cette vidéo sorte comme la personne le veut :
- sous-titres mot à mot ou non (série parlée) ; si l'exemple n'en montre AUCUN, cache-les \
(sous_titres_caches) plutôt que de retirer la série parlée : les images par mot et les éléments \
repris continuent de tomber sur les mots. Leur POLICE, leur TAILLE et leur casse restent celles du \
plateau (la personne les veut comme dans toutes ses vidéos) : ne règle ni taille_texte ni majuscules \
d'après l'exemple, seulement si elle le demande ;
- les silences de la première catégorie : "tous" si ça doit s'enchaîner serré en jump cuts, "bords" sinon ;
- musique de fond ou non, et son volume (0,1 sous une voix) ;
- un texte à l'écran SEULEMENT si les précisions le donnent mot pour mot : le sujet change chaque jour, un texte copié de l'exemple serait faux dès demain. Ce que le monteur de l'exemple a POSÉ sur l'image (captures de l'app, autocollants, logo, code) est DÉJÀ repris tout seul par le plateau et reposé au même moment sur chaque prise (« ÉLÉMENTS REPRIS DE L'EXEMPLE » dans l'état) : n'ajoute ni texte fixe ni image pour les refaire, et ne les mets pas dans « manque ». Les sous-titres gardent le style du plateau (un mot à la fois si l'exemple le fait).
N'ajoute AUCUNE catégorie pour les plans de la vidéo exemple, ne change pas l'ordre, n'exporte rien. \
Ne touche pas à ce qui est déjà bien réglé. Une précision sur ce qu'il faut GARDER ou RETIRER de ce \
qui est dit (« enlève quand je dis le nom du client », « garde mes hésitations ») n'est PAS à régler \
ici et n'est PAS un manque : le plateau la relit à chaque prise, au moment de couper — dis simplement \
qu'elle sera suivie. Ce que la personne demande d'autre et que le plateau ne sait pas faire va dans \
« manque ». Réponds en une ou deux phrases : ce que tu as réglé."""


def ia_appliquer_ici(cid, changements):
    """Joue sur le serveur les changements de Claude qui ne visent que
    CETTE serie et n'attendent pas de clic (memes routes, memes gardes que
    la page). -> (photo pour « Annuler », phrases faites, changements
    restants : a confirmer, ou refuses)."""
    base = f"/api/series/{cid}"
    a_nous = lambda u: str(u or "") == base or str(u or "").startswith(base + "/")  # noqa: E731
    surs = [x for x in changements if not x.get("erreur") and not x.get("confirmer")
            and x.get("requetes")
            and all(r.get("m") in ("POST", "PUT", "NOUVELLE") and a_nous(r.get("url"))
                    for r in x["requetes"])]
    photo = ia_photo([cid], []) if surs else ""
    faits, restent = [], []
    for x in changements:
        if not any(x is y for y in surs):
            restent.append(x)
            continue
        try:
            for r in x["requetes"]:
                if r["m"] == "NOUVELLE":
                    st, d = interne("POST", r["url"] + "/slots", {"name": r.get("nom")}, auto=True)
                    if st < 400 and r.get("champs"):
                        neuve = d["slots"][-1]
                        st, d = interne("PUT", r["url"], {"slots": [
                            dict(r["champs"], id=y["id"]) if y["id"] == neuve["id"] else {"id": y["id"]}
                            for y in d["slots"]]}, auto=True)
                else:
                    st, d = interne(r["m"], r["url"], r.get("body") or {}, auto=True)
                if st >= 400:
                    raise ValueError((d or {}).get("erreur") or f"erreur {st}")
            faits.append(x["texte"])
        except Exception as e:                                  # noqa: BLE001
            restent.append(dict(x, erreur=True, texte=f"{x.get('texte')} — {e}"))
    return photo, faits, restent


def gabarit_regler(cid, progres=None, rythme=False):
    """Regle l'habillage d'une serie « prise » d'apres sa video exemple et
    les precisions. -> {reponse, changements, manque} : comme le Monteur,
    Claude rend des ACTIONS et c'est l'interface qui les applique."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    images, faits = [], ""
    ed = exemple_dir(cid)
    ex = next(iter(sorted(ed.glob("exemple.*"))), None) if ed.is_dir() else None
    if ex:
        d = ia.duree(ex) or 0.0
        if d > 0:
            # Des TRANCHES egales, pas les plans : un talking head monte
            # en jump cuts a trente « plans » qui se ressemblent tous.
            n = max(2, min(5, int(d // 3) or 2))
            pl = [(round(d * i / n, 2), round(d * (i + 1) / n, 2)) for i in range(n)]
            # Des TRANCHES, pas des plans : leurs bords ne sont pas des coupes
            # (`coupes=False`), mais le zoom de chacune se mesure quand meme.
            images, faits = ia.lire_exemple(str(ex), pl, progres, coupes=False)
            images = [("Vidéo exemple — " + lg, img) for lg, img in images]
            faits = ("\nLA VIDÉO EXEMPLE (la référence ; « plan » = une tranche de temps, pas une "
                     "coupe) :\n" + faits)
            # Ses jump cuts et ses punch-in, MESURES (un nouvel exemple
            # seulement : une precision ne remesure pas ce qu'on a pu
            # regler a la main depuis). Le punch-in est pose ici, sans
            # Claude : c'est une mesure, pas un gout.
            if rythme:
                try:
                    if progres:
                        progres("Je mesure le rythme des coupes de l'exemple…")
                    ry = ia.rythme_exemple(str(ex))
                    c = load_serie(cid)
                    sl = prise_slot(c)
                    if sl is not None:
                        if ry["punch"] > 1:
                            sl["punch_in"] = ry["punch"]
                        else:
                            sl.pop("punch_in", None)
                        save_serie(c)
                    if ry["phrase"]:
                        faits += "\n" + ry["phrase"]
                except Exception as e:                          # noqa: BLE001
                    print(f"[rythme] {cid} : {e}", flush=True)
    if progres:
        progres("Claude règle le montage…")
    # Ses propres prises et sa derniere video : ce que Claude regle, il le voit.
    imgs2, dit = ia_regard(c)
    notes = (c.get("prise_notes") or "").strip()
    if rythme:
        faits += ("\n\nC'EST UN NOUVEL EXEMPLE, DONC UN NOUVEAU FORMAT : l'habillage de la série vient "
                  "d'être remis à zéro (sous-titres, musique, textes). Règle-le en entier d'après CET "
                  "exemple, pas d'après les vidéos d'avant.")
    demande = GABARIT_DEMANDE + ("\n\nPRÉCISIONS DE LA PERSONNE :\n" + notes if notes
                                  else "\n\n(Aucune précision : suis la vidéo exemple.)") + consignes_texte(c)
    camp = c.get("campaign_id")
    r = ia.parler(demande, ia_contexte_detail(camp, cid) + faits + dit, [],
                  (images + imgs2)[:26], autonome=True)
    return {"reponse": r.get("reponse") or "",
            "changements": ia_traduire(r.get("actions"), camp, cid, auto=True),
            "manque": str(r.get("manque") or "").strip()[:600]}


# LE CALQUE DE L'EXEMPLE (25/11, « rien du montage de la video d'exemple a ete
# garde ») : dans une serie « on the spot », ce que le monteur de l'exemple
# a pose par-dessus la personne — capture de l'app, autocollant, logo, code
# — est releve (Claude situe, `calque.py` mesure et decoupe) puis repose a
# chaque prise sur les MEMES MOTS. Les sous-titres prennent la forme de
# ceux de l'exemple. Range dans `calque` sur la serie ; les films sont a
# cote de l'exemple (`calque-<n>.mov`), donc refaits quand il change.
# RETIRER CE QU'ON A DEPOSE (25/11, « faut que je puisse enlever la video
# d'exemple et de moi que j'ai uploadee »). Rien n'est efface pour de bon :
# tout part a la Corbeille (`portable.a_la_corbeille`), comme le « × » d'un
# clip. Un fichier filme ne se refait pas, un clic a cote ne doit rien couter.
def prise_retirer(cid, clip):
    """Retire une prise : la video deposee ET la video montee a partir
    d'elle, avec ce qui ne valait que pour elle (reprises, coupe, mots
    corriges). -> (nombre de fichiers mis a la corbeille, ou)."""
    c = load_serie(cid)
    sl = prise_slot(c) if c else None
    if not sl:
        raise ValueError("Cette série n'a pas de prise du jour")
    nom = safe_filename(clip)
    lie = Path(sl["path"]) if sl.get("path") else None
    if lie and not within(CLIPS_DIR, lie):
        raise PermissionError("Cette prise vit dans un dossier lié hors du plateau : "
                              "retire-la depuis le Finder.")
    racine = lie if lie else SERIES_DIR / cid / "slots" / sl["id"]
    src = racine / nom
    if not within(racine, src) or not src.is_file():
        raise FileNotFoundError("Prise introuvable")
    secours = ROOT / "_corbeille" / safe_filename(c.get("name") or cid)
    n, ou = 0, ""
    video = (c.get("prises_faites") or {}).get(nom)
    if video:
        od = Path(remixer.output_dir(SERIES_DIR / cid, c))
        f = od / safe_filename(video)
        if within(od, f) and f.is_file():
            ou = portable.a_la_corbeille(f, secours) or ou
            n += 1 if ou else 0
            (SERIES_DIR / cid / "thumbs" / (f.name + ".jpg")).unlink(missing_ok=True)
            try:
                v = plateau.video_by_path(str(f))
                if v:
                    plateau.delete_video(v["id"])
            except Exception:                                   # noqa: BLE001
                pass
    r = portable.a_la_corbeille(src, secours)
    if not r and src.exists():
        raise OSError("Impossible de retirer cette prise")
    n, ou = n + 1, r or ou
    (SERIES_DIR / cid / "thumbs" / (nom + ".jpg")).unlink(missing_ok=True)
    c = load_serie(cid)
    (c.get("prises_faites") or {}).pop(nom, None)
    sl = prise_slot(c)
    (sl.get("par_clip") or {}).pop(nom, None)
    corr = ((c.get("editor") or {}).get("captions") or {}).get("corr") or {}
    for k in [k for k in corr if k.startswith(nom + "|")]:
        corr.pop(k, None)
    save_serie(c)
    sync_all_outputs()
    return n, ou


def exemple_retirer(cid):
    """Retire la video exemple de la serie : la copie (a la corbeille), ses
    extraits, ses images de plans et son calque. Le reste de la recette ne
    bouge pas — parties, reglages, « Ton script » (corrige a la main, il
    vaut encore) : l'exemple suivant les refera."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    # Une serie on the spot garde ce format dans ses archives : retirer
    # l'exemple ne doit pas empecher de le reprendre demain.
    if c.get("prise"):
        try:
            format_sauver(cid)
            c = load_serie(cid)
            c.pop("format_id", None)
            save_serie(c)
        except Exception:                                       # noqa: BLE001
            pass
    d = exemple_dir(cid)
    ou = ""
    if d.is_dir():
        for f in sorted(d.iterdir()):
            if f.name.startswith("exemple."):
                ou = portable.a_la_corbeille(f, ROOT / "_corbeille" / safe_filename(c.get("name") or cid)) or ou
            elif f.is_file():
                f.unlink(missing_ok=True)       # tire de l'exemple : se refait
    ia_ = c.get("ia") or {}
    for k in ("exemple", "exemple_url", "plans"):
        ia_.pop(k, None)
    # Les parties gardent leur consigne et leur script, pas le renvoi vers
    # des images de plans qui n'existent plus (elles s'afficheraient cassees).
    for sl in c.get("slots") or []:
        sl.pop("plans", None)
    c.pop("calque", None)
    save_serie(c)
    return ou


def calque_nous(c):
    """Ce qu'on sait de NOUS, pour remplacer un code ou un pseudo de
    l'exemple par le notre. Ni identifiants ni mots de passe."""
    bouts = []
    if consignes_texte(c):
        bouts.append("CONSIGNES DE LA PERSONNE (elles passent avant tout ; ce qu'elles disent "
                     "de ne pas reprendre, ne le relève pas) :\n" + consignes_texte(c, titre=False))
    camp = plateau.campaign(int(c["campaign_id"])) if str(c.get("campaign_id") or "").isdigit() else None
    if camp:
        m = camp_matiere(camp)
        if m.get("fiche"):
            bouts.append("FICHE DU DEAL :\n" + m["fiche"][:3000])
    if (c.get("prise_notes") or "").strip():
        bouts.append("PRÉCISIONS DE LA PERSONNE :\n" + c["prise_notes"].strip()[:1500])
    textes = [str(b.get("texte") or "").strip() for b in ((c.get("editor") or {}).get("blocs") or [])]
    textes += [str(x).strip() for sl in c.get("slots") or [] for x in (sl.get("captions") or [])]
    textes += [str(x).strip() for x in (c.get("captions") or [])][:6]
    textes = [x for x in dict.fromkeys(textes) if x]
    if textes:
        bouts.append("TEXTES DÉJÀ ÉCRITS DANS NOTRE SÉRIE :\n" + "\n".join("- " + x[:200] for x in textes[:20]))
    return "\n\n".join(bouts)


PRECISIONS = "precisions"        # les images jointes au fil du monteur, dans la serie


def precision_image(cid, data, nom=""):
    """Range une image jointe a « Precisions pour le monteur » : n'importe
    quel format que ffmpeg lit (jpg, png, heic, webp, une capture), ramene
    en JPEG de 1600 px au plus. -> le NOM du fichier."""
    d = SERIES_DIR / cid / PRECISIONS
    d.mkdir(parents=True, exist_ok=True)
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(safe_filename(nom or "image")).stem)[:40] or "image"
    dst = d / f"{base}-{uuid.uuid4().hex[:6]}.jpg"
    with tempfile.NamedTemporaryFile(suffix=Path(nom or "x.img").suffix or ".img", delete=False) as t:
        t.write(data)
        src = t.name
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", src, "-frames:v", "1",
                            "-vf", "scale='min(1600,iw)':'min(1600,ih)':force_original_aspect_ratio=decrease",
                            "-q:v", "3", str(dst)], capture_output=True)
    finally:
        os.unlink(src)
    if r.returncode != 0 or not dst.is_file() or dst.stat().st_size < 200:
        dst.unlink(missing_ok=True)
        raise ValueError("Ce fichier n'est pas une image lisible")
    return dst.name


def precision_images(cid, noms):
    """Les chemins des images nommees, qui existent bien dans la serie."""
    d = SERIES_DIR / cid / PRECISIONS
    out = []
    for n in noms or []:
        n = str(n)
        if re.fullmatch(r"[A-Za-z0-9_.-]+\.jpg", n) and (d / n).is_file():
            out.append(str(d / n))
    return out[:8]


def calque_analyser(cid, progres=None):
    """Releve et decoupe ce qui est pose sur la video exemple de la serie.
    -> un resume {elements: n, noms, inconnus, sous_titres, retires}."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    ed = exemple_dir(cid)
    ex = next(iter(sorted(ed.glob("exemple.*"))), None) if ed.is_dir() else None
    if not ex:
        raise ValueError("Dépose d'abord la vidéo exemple")
    mots = []
    if transcription.disponible():
        if progres:
            progres("Écoute de la vidéo exemple…")
        mots = [m for m in transcription.mots(str(ex), precis=True)
                if not any(h in str(m[0]).lower() for h in transcription._HALLUCINATIONS)]
    r = ia.elements_exemple(str(ex), mots, calque_nous(c), progres)
    if progres:
        progres("Découpe des éléments de l'exemple…")
    mes, inst = calque.mesurer(str(ex), r["elements"])
    els = calque.extraire(str(ex), mes, ed, inst)
    vw, vh, d = calque._dims(str(ex))
    c = load_serie(cid)
    st = r.get("sous_titres") or {}
    # Ou est la tete de la personne de l'exemple (30/11) : les elements se
    # replacent par rapport a NOTRE tete avec le meme ecart (`calque.poser`).
    # Une tete par seconde, la mediane : un doigt leve ne compte pas.
    tetes = []
    try:
        import detourage
        if detourage.disponible():
            for k in range(int(d)):
                r_ = detourage.tete(str(ex), float(k), float(k) + 1.0, pas=0.5)
                if r_ and r_[0] >= 0.05:
                    tetes.append(r_[0])
    except Exception:                                           # noqa: BLE001
        tetes = []
    fiche = {"t": time.time(), "duree": round(d, 2), "larg": vw, "haut": vh,
             "tete_ex": (round(sorted(tetes)[len(tetes) // 2], 3) if tetes else None),
             "mots": [[w, round(a, 2), round(b, 2)] for w, a, b in mots],
             "elements": els, "sous_titres": st,
             "inconnus": [e["nom"] for e in els if e.get("texte_nous") == "?"], "retires": []}
    # Un texte que l'exemple ne montre qu'un instant (le code, a la fin)
    # etait jusque-la pose en bloc fixe sur TOUTE la video : il part, le
    # calque l'ecrit au bon moment.
    nrm = lambda x: re.sub(r"[^a-z0-9]", "", str(x).lower())
    nous = [nrm(e["texte_nous"]) for e in els if e.get("texte_nous") and e["texte_nous"] != "?"]
    edi = c.get("editor") or {}
    if nous and edi.get("blocs"):
        garde = []
        for b in edi["blocs"]:
            if any(n and n in nrm(b.get("texte")) for n in nous):
                fiche["retires"].append(str(b.get("texte") or ""))
            else:
                garde.append(b)
        edi["blocs"] = garde
    # LES SOUS-TITRES GARDENT LE STYLE DE LA MAISON (28/11, « change le font
    # des captions, je sais pas pourquoi tu les as mis bizarre et full gros :
    # garde-les comme toutes les autres captions que tu fais pour mes
    # videos »). Avant, ils prenaient la forme de ceux de l'exemple :
    # majuscules et taille 119 sur Rip Skit. Seul le rythme est repris (un
    # mot a la fois, comme le skill « montage ») ; taille, casse et hauteur
    # restent ceux du plateau.
    if st.get("presents") and st.get("un_mot_a_la_fois"):
        c.setdefault("editor", {}).setdefault("captions", {})["mots"] = 1
    c["calque"] = fiche
    save_serie(c)
    return {"elements": len(els), "noms": [e["nom"] for e in els],
            "inconnus": fiche["inconnus"], "retires": fiche["retires"],
            "sous_titres": bool(st.get("presents"))}


def calque_phrase(r):
    """Le resume du calque en une phrase a afficher."""
    if not r or not r.get("elements"):
        return "Je n'ai trouvé aucun élément posé sur la vidéo exemple."
    ph = (f"J'ai repris {r['elements']} élément" + ("s" if r["elements"] > 1 else "")
          + " de la vidéo exemple (" + ", ".join(r["noms"][:8]) + ") : ils seront posés au même "
          "moment sur chaque prise.")
    if r.get("retires"):
        ph += " Le texte fixe « " + " », « ".join(r["retires"][:3]) + " » est retiré : il apparaît maintenant au même moment que dans l'exemple."
    if r.get("inconnus"):
        ph += " Il me manque TA valeur pour : " + ", ".join(r["inconnus"][:4]) + " — donne-la-moi et je l'ajoute."
    return ph


def script_exemple(cid, progres=None, consigne=""):
    """Transcrit la video exemple de la serie et, avec Claude, ecrit le
    script adapte au client (voir `ia.script_adapte`). Range dans
    `script_exemple` : {original, adapte, remarque, t}. Sans Claude :
    l'original seul. Leve ValueError avec une phrase a afficher."""
    import transcription
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    ed = exemple_dir(cid)
    ex = next(iter(sorted(ed.glob("exemple.*"))), None) if ed.is_dir() else None
    if not ex:
        raise ValueError("Dépose d'abord la vidéo exemple")
    if not transcription.disponible():
        raise ValueError("Il faut le modèle de sous-titres pour transcrire : "
                         "panneau de l'app (la pastille de version), « Modèle de sous-titres ».")
    if progres:
        progres("Transcription de l'exemple…")
    mots = transcription.mots(str(ex))
    # Ce que whisper invente sur de la musique, ligne par ligne (une
    # transcription deja en cache a pu etre faite avant le filtre).
    original = "\n".join(l for l in ia.texte_des_mots(mots).splitlines()
                          if not any(h in l.lower() for h in transcription._HALLUCINATIONS))
    if not original.strip():
        raise ValueError("Personne ne parle dans la vidéo exemple : rien à transcrire. "
                         "Écris ton script à la main, ou prends un exemple où quelqu'un parle.")
    fiche = {"original": original, "adapte": "", "remarque": "", "t": time.time()}
    if ia.disponible()[0]:
        if progres:
            progres("Claude écrit ton script…")
        docs = ""
        camp = plateau.campaign(int(c["campaign_id"])) if str(c.get("campaign_id") or "").isdigit() else None
        if camp:
            m = camp_matiere(camp)
            docs = "\n\n".join(x for x in (
                ("FICHE DU DEAL :\n" + m["fiche"]) if m["fiche"] else "",
                ("BRIEF :\n" + m["brief"][:40000]) if m["brief"] else "",
                ("CONTRAT :\n" + m["contrat"][:20000]) if m["contrat"] else "") if x)
        try:
            fiche["adapte"], fiche["remarque"] = ia.script_adapte(
                original, docs, c.get("prise_notes") or "",
                "\n".join(x for x in (consignes_texte(c, titre=False), consigne) if x),
                ia.duree(ex) or 0.0)
        except ia.IAError as e:
            fiche["remarque"] = f"Claude n'a pas pu écrire le script : {e}"
    c = load_serie(cid)
    c["script_exemple"] = fiche
    save_serie(c)
    return fiche


def generer_serie(cid, c, count, progress=None, stop_flag=None):
    """LA porte de toute generation (a la main, file d'attente, envoi
    auto) : une serie `prise` ne remixe jamais, d'ou qu'on la lance. Sans
    cette porte unique, l'envoi auto aurait reposte la prise d'hier."""
    if prise_slot(c):
        return monter_prises(cid, c, count, progress, stop_flag)
    # UN SPLIT SE CALE AVANT DE SE MONTER (23/11). Des clips arrives par le
    # Finder ou par « Deposer ici » n'ont jamais ete regardes : sans repere,
    # le haut changeait a une duree fixe pendant que chaque clip du bas
    # coupe a SON instant. Ici, seulement les clips qui n'ont pas encore
    # leurs reperes — une fois faits, ce passage ne coute plus rien. Une
    # panne de Claude ne bloque jamais un montage.
    # LES BONS MOMENTS AUSSI (24/11) : les clips qu'un detecteur plus ancien
    # avait regardes, et ceux arrives par le Finder depuis. Seulement dans
    # une serie que le monteur a deja prise en main — une serie reglee a la
    # main avant lui se monte comme elle l'a toujours fait.
    try:
        if ((c.get("moments_vus") or (c.get("ia") or {}).get("exemple"))
                and ia.disponible()[0]):
            if ia_moments(cid, (lambda m: progress(0, count, m)) if progress else None,
                          neufs=True):
                c2 = load_serie(cid)
                if c2:
                    c["slots"] = c2["slots"]
    except Exception:                                           # noqa: BLE001
        pass
    try:
        if c["settings"].get("split") and ia.disponible()[0]:
            # Jamais les ETAPES ici : leurs durees ont pu etre reglees a la
            # main, et « quand commence l'etape » est un choix de montage.
            # Seulement ce qui se mesure sans discussion (rendez-vous, coupe).
            faits = ia_calage(cid, (lambda m: progress(0, count, m)) if progress else None,
                              etapes=False, neufs=True)
            if faits:
                c2 = load_serie(cid)
                if c2:
                    c["slots"] = c2["slots"]
    except Exception:                                           # noqa: BLE001
        pass
    # Les images auto des clips ou l'on parle (quelques-uns par generation).
    try:
        images_auto_serie(cid, c, progress)
    except Exception as e:                                      # noqa: BLE001
        print(f"[images auto] {cid} : {e}", flush=True)
    return remixer.generate(SERIES_DIR / cid, c, count, progress=progress, stop_flag=stop_flag)


def start_job(cid, count):
    c = load_serie(cid)
    with JOBS_LOCK:
        for j in JOBS.values():
            if j["serie"] == cid and j["status"] == "running":
                return None, "Une génération est déjà en cours pour cette série."
        jid = uuid.uuid4().hex[:12]
        JOBS[jid] = {"id": jid, "serie": cid, "total": count, "done": 0,
                     "message": "Démarrage…", "status": "running",
                     "error": "", "made": [], "stop": False}

    def worker():
        def progress(done, total, msg):
            with JOBS_LOCK:
                JOBS[jid]["done"] = done
                JOBS[jid]["message"] = msg

        def stopped():
            with JOBS_LOCK:
                return JOBS[jid]["stop"]

        if not claim_serie(cid):
            with JOBS_LOCK:
                JOBS[jid]["status"] = "error"
                JOBS[jid]["error"] = ("Une génération tourne déjà sur cette série "
                                      "(file d'attente ?). Attends qu'elle finisse.")
                JOBS[jid]["message"] = "Occupée"
            return
        try:
            made = generer_serie(cid, c, count,
                                 progress=progress, stop_flag=stopped)
            register_made(cid, made)
            with JOBS_LOCK:
                JOBS[jid]["made"] = made
                JOBS[jid]["done"] = len(made)
                JOBS[jid]["status"] = "stopped" if JOBS[jid]["stop"] else "done"
                JOBS[jid]["message"] = (f"{len(made)} vidéo(s) générée(s)"
                                        if made else "Arrêté")
        except Exception as e:                                  # noqa: BLE001
            with JOBS_LOCK:
                JOBS[jid]["status"] = "error"
                JOBS[jid]["error"] = str(e)
                JOBS[jid]["message"] = "Erreur"
        finally:
            release_serie(cid)

    threading.Thread(target=worker, daemon=True).start()
    return jid, ""


# ------------------------------------------------------------------
# Dossier unique regroupant toutes les videos generees
# ------------------------------------------------------------------
# ------------------------------------------------------------------
# Publication (Buffer -> Instagram)
# ------------------------------------------------------------------

PUBLISHED_FILE = ROOT / "published.json"

def draw_description(cid):
    """Legende Instagram pour la prochaine video de cette serie.

    Meme principe que les textes incrustes: on pioche dans un sac melange
    plutot qu'au hasard, pour que les 25 videos du jour n'aient pas trois
    fois la meme legende d'affilee. Le sac est range dans le bags.json de
    la serie, sous une cle qui lui est propre."""
    c = load_serie(cid)
    pool = [d for d in (c or {}).get("descriptions", []) if d.strip()]
    if not pool:
        return ""
    d = serie_path(cid)
    bags = remixer.load_bags(d)
    got = remixer.draw_from_bag(bags, "descriptions", pool, 1)
    remixer.save_bags(d, bags)
    return got[0] if got else ""




def load_published():
    """Ce qui a deja ete envoye, indexe par nom de fichier video."""
    try:
        with open(PUBLISHED_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_published(d):
    tmp = PUBLISHED_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(str(tmp), str(PUBLISHED_FILE))


# ------------------------------------------------------------------
# Buffer : le bon compte pour chaque campagne
# ------------------------------------------------------------------
# Chaque campagne a SON compte Instagram (`ig_handle`). On le retrouve parmi
# les comptes connectes a Buffer par son nom d'utilisateur. Avant, tout
# partait vers un seul compte « par defaut », quelle que soit la campagne:
# une video MeDo serait sortie sur le compte Replit.
#
# La liste est gardee 30 minutes: la fiche campagne l'affiche et chaque
# publication en a besoin, inutile d'interroger Buffer a chaque fois.
# (Buffer limite le nombre d'appels a son API — avertissement recu le
# 24/09 — et cette liste ne bouge que lorsqu'on connecte un compte.)
_CANAUX = {"t": 0.0, "liste": None, "erreur": None}
_CANAUX_LOCK = threading.Lock()
CANAUX_FICHIER = ROOT / ".buffer-canaux.json"
# LES APPELS A BUFFER, REDUITS AU REQUIS (23/11, « baisse le nombre de
# requetes pour juste faire celles requises »). Le seul appel indispensable
# est celui qui envoie une video. Avant : la liste des comptes relue toutes
# les six heures ET a chaque redemarrage du plateau (elle ne vivait qu'en
# memoire), l'entretien quatre fois par jour a trois appels par compte, et
# l'etat de la file redemande a chaque ouverture de l'onglet Publier.
# Maintenant la liste est gardee SUR DISQUE sept jours : un compte ne se
# branche pas tous les jours, et quand on vient d'en brancher un, « Revérifier »
# ou « connecte Buffer » la relisent (`frais`). Un compte DECONNECTE garde
# sa relecture horaire : c'est le seul cas ou la liste change sans nous.
CANAUX_TTL = 7 * 86400


def canaux_buffer(frais=False):
    with _CANAUX_LOCK:
        if _CANAUX["liste"] is None and not frais:
            try:
                d = json.loads(CANAUX_FICHIER.read_text("utf-8"))
                if isinstance(d.get("liste"), list):
                    _CANAUX.update(t=float(d.get("t") or 0), liste=d["liste"], erreur=None)
            except (OSError, ValueError, TypeError):
                pass
        ttl = 3600 if any(x.get("isDisconnected") for x in (_CANAUX["liste"] or [])) else CANAUX_TTL
        if not frais and _CANAUX["liste"] is not None and time.time() - _CANAUX["t"] < ttl:
            return _CANAUX["liste"]
    cfg = publisher.load_config()
    if not cfg.get("buffer_api_key"):
        return []
    try:
        liste = publisher.buffer_channels(cfg["buffer_api_key"])
        err = None
    except publisher.PublishError as e:
        # Buffer injoignable : la liste d'avant vaut mieux qu'une liste vide,
        # qui ferait dire « aucun compte » a tout le plateau.
        with _CANAUX_LOCK:
            vieille = _CANAUX["liste"]
            _CANAUX.update(t=time.time() - CANAUX_TTL + 900, erreur=str(e),
                           liste=vieille if vieille else [])
            return _CANAUX["liste"]
    with _CANAUX_LOCK:
        _CANAUX.update(t=time.time(), liste=liste, erreur=err)
    try:
        CANAUX_FICHIER.write_text(json.dumps({"t": time.time(), "liste": liste}), "utf-8")
    except OSError:
        pass
    return liste


# ------------------------------------------------------------------
# LES STATS INSTAGRAM, EN DIRECT (25/11, voir instagram.py). Le module lit
# Meta et range les chiffres ; ici on les RATTACHE a ce que le plateau sait
# deja : quelle video est partie, de quelle serie, a quelle heure
# (`published.json`). C'est ce qui repond a « quelle recette marche ».
# ------------------------------------------------------------------

IG_ECART_S = 25 * 60        # une publication et son envoi : meme heure, a 25 min pres


def ig_canaux_noms():
    """{identifiant de compte Buffer: pseudo}, lu dans la liste DEJA gardee
    sur disque : aucun appel a Buffer pour afficher des stats."""
    with _CANAUX_LOCK:
        liste = _CANAUX["liste"]
    if liste is None:
        try:
            liste = json.loads(CANAUX_FICHIER.read_text("utf-8")).get("liste") or []
        except (OSError, ValueError, TypeError, AttributeError):
            liste = []
    return {x.get("id"): _pseudo(x.get("name") or x.get("displayName"))
            for x in liste if isinstance(x, dict) and x.get("id")}


def ig_rattacher(nom, medias):
    """{id de la publication: (video, serie)} : la video du plateau partie
    sur CE compte a l'heure ou la publication est apparue. Le compte, quand
    on le connait ; la meme legende departage deux envois voisins. Une
    publication faite a la main dans Instagram ne se rattache a rien, et
    c'est juste."""
    import bisect
    canaux = ig_canaux_noms()
    pub = []
    for video, r in load_published().items():
        if not isinstance(r, dict) or r.get("status") == "error" or not r.get("due_at"):
            continue
        t = instagram._epoch(r["due_at"])
        if t:
            pub.append((t, video, str(r.get("serie") or ""), str(r.get("texte") or "").strip(),
                        canaux.get(r.get("channel_id"))))
    pub.sort(key=lambda x: x[0])
    temps = [x[0] for x in pub]
    out, pris = {}, set()
    # Une video publiee EN DIRECT porte l'identifiant de sa publication :
    # la, rien a deviner.
    exact = {str(r.get("ig_media")): (video, str(r.get("serie") or ""))
             for video, r in load_published().items()
             if isinstance(r, dict) and r.get("ig_media")}
    for m in medias:
        if str(m.get("id")) in exact:
            out[m["id"]] = exact[str(m["id"])]
            pris.add(exact[str(m["id"])][0])
    for m in sorted(medias, key=lambda x: x.get("t") or 0):
        if m["id"] in out:
            continue
        t = float(m.get("t") or 0)
        leg = str(m.get("legende") or "").strip()[:60]
        mieux = None
        i = bisect.bisect_left(temps, t - IG_ECART_S)
        while i < len(pub) and pub[i][0] <= t + IG_ECART_S:
            pt, video, serie, texte, canal = pub[i]
            i += 1
            if video in pris or (canal and canal != nom):
                continue
            note = abs(pt - t) - (600 if texte and leg and texte[:60] == leg else 0)
            if mieux is None or note < mieux[0]:
                mieux = (note, video, serie)
        if mieux:
            out[m["id"]] = (mieux[1], mieux[2])
            pris.add(mieux[1])
    return out


def ig_fiche(nom):
    """Tout ce que la page montre d'un compte : abonnes, vues de la semaine,
    moyenne et meilleure video, le detail par SERIE, les dernieres
    publications. Calcule sur les chiffres ranges — aucun appel a Meta."""
    nom = instagram.pseudo(nom)
    c = instagram.compte(nom)
    if not c:
        return {"compte": nom, "branche": False}
    s = instagram.stats(nom) or {}
    medias = s.get("medias") or []
    rat = ig_rattacher(nom, medias)
    maintenant = time.time()
    noms_series = {}

    def nom_serie(sid):
        if sid and sid not in noms_series:
            noms_series[sid] = (load_serie(sid) or {}).get("name") or ""
        return noms_series.get(sid) or ""

    def depuis(j):
        return [m for m in medias if maintenant - float(m.get("t") or 0) <= j * 86400]

    def resume(liste):
        vus = [m for m in liste if m.get("vues") is not None]
        tot = sum(int(m.get("vues") or 0) for m in vus)
        top = max(vus, key=lambda m: m.get("vues") or 0) if vus else None
        return {"n": len(liste), "vues": tot,
                "moyenne": int(round(tot / len(vus))) if vus else None,
                "meilleure": {"vues": top.get("vues"), "lien": top.get("lien"),
                              "t": top.get("t")} if top else None}

    par = {}
    for m in depuis(30):
        _video, sid = rat.get(m["id"], ("", ""))
        if sid:
            par.setdefault(sid, []).append(m)
    series = sorted(({"id": sid, "nom": nom_serie(sid) or sid, **resume(ms)}
                     for sid, ms in par.items()),
                    key=lambda x: -(x["moyenne"] or 0))
    # Les abonnes d'il y a une semaine : le releve le plus proche, pas avant.
    histo = s.get("histo") or {}
    il_y_a = time.strftime("%Y-%m-%d", time.localtime(maintenant - 7 * 86400))
    avant = [histo[j] for j in sorted(histo) if j <= il_y_a and histo[j] is not None]
    file = direct_file(nom)
    rates = [r for r in load_published().values()
             if isinstance(r, dict) and r.get("direct") and r.get("compte") == nom
             and (r.get("status") == "error" or r.get("erreur"))]
    return {"compte": nom, "branche": True, "type": c.get("type"),
            "direct": bool(c.get("direct")),
            "file": {"n": len(file), "prochain": file[0][0] if file else 0,
                     "erreur": (rates[-1].get("erreur") or rates[-1].get("error") or "") if rates else ""},
            "expire_j": c.get("expire_j"), "erreur": c.get("erreur") or "",
            "releve": s.get("t") or 0, "abonnes": s.get("abonnes"),
            "abonnes_7j": (s.get("abonnes") - avant[-1])
                          if avant and s.get("abonnes") is not None else None,
            "publications": s.get("publications"),
            "semaine": resume(depuis(7)), "mois": resume(depuis(30)),
            "series": series,
            "medias": [{"t": m.get("t"), "lien": m.get("lien"), "reel": m.get("reel"),
                        "legende": (m.get("legende") or "")[:90],
                        "vues": m.get("vues"), "portee": m.get("portee"),
                        "likes": m.get("likes"), "com": m.get("com"),
                        "partages": m.get("partages"), "enreg": m.get("enreg"),
                        "regarde": m.get("regarde"),
                        "serie": rat.get(m["id"], ("", ""))[1],
                        "serie_nom": nom_serie(rat.get(m["id"], ("", ""))[1])}
                       for m in medias[:60]]}


# ------------------------------------------------------------------
# LA PUBLICATION DIRECTE SUR INSTAGRAM (25/11, « le but c'est que ca poste
# a partir de ca »). Un compte branche dont on a ALLUME la publication
# directe devient un CANAL, comme un compte Buffer : meme plan de la
# journee, memes heures, meme journal — seul le dernier geste change. La
# ou Buffer recevait la video avec son heure et s'en occupait, c'est le
# plateau qui la garde (sur R2, Instagram vient la chercher par son lien)
# et qui la publie a l'heure dite (`tour_directs`, a chaque passage de la
# boucle). Plus de file de 10 ni de quota d'appels ; en echange
# l'ordinateur doit etre allume a l'heure — une video en retard part au
# reveil, une par compte et par passage, jamais deux a moins de
# `DIRECT_ECART_S`.
# ------------------------------------------------------------------

DIRECT_PREFIXE = "ig:"
DIRECT_FILE_MAX = 60        # la file est a nous : la journee entiere y tient
DIRECT_ECART_S = 25 * 60    # deux publications d'un meme compte, au plus pres
DIRECT_ESSAIS = 3           # refus d'Instagram avant d'abandonner une video
_DIRECT_VERROU = threading.Lock()


def canal_direct(pseudo):
    """Le canal « publication directe » de ce compte, ou None s'il n'est
    pas branche ou pas allume."""
    pseudo = instagram.pseudo(pseudo)
    if not pseudo or pseudo not in instagram.directs():
        return None
    return {"id": DIRECT_PREFIXE + pseudo, "name": pseudo, "displayName": pseudo,
            "service": "instagram", "direct": True}


def est_direct(channel_id):
    return str(channel_id or "").startswith(DIRECT_PREFIXE)


def direct_programmer(cfg, path, channel_id, caption, due_at, duree=None):
    """Range une video dans la file directe : deposee sur R2 (Instagram la
    lira par ce lien), publiee a `due_at` par `tour_directs`. Meme forme
    d'enregistrement que `publisher.publish_video`."""
    if not publisher.status(cfg)["r2"]:
        raise publisher.PublishError(
            "Stockage R2 non configuré : Instagram vient chercher la vidéo par un lien public.")
    avert = publisher.check_video(str(path), duree)
    key = f"{int(time.time())}-{Path(path).name}"
    url = publisher.r2_put(cfg, key, str(path))
    return {"status": "queued", "direct": 1, "compte": channel_id[len(DIRECT_PREFIXE):],
            "due_at": due_at or time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "video_url": url, "r2_key": key, "channel_id": channel_id,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "warnings": avert}


def direct_file(pseudo=None):
    """Ce qui attend dans la file directe : [(heure unix, video, fiche)],
    dans l'ordre, pour un compte ou pour tous."""
    out = []
    for nom, r in load_published().items():
        if (isinstance(r, dict) and r.get("direct") and r.get("status") == "queued"
                and (pseudo is None or r.get("compte") == pseudo)):
            out.append((instagram._epoch(r.get("due_at")), nom, r))
    return sorted(out, key=lambda x: x[0])


def tour_directs():
    """Publie ce dont l'heure est venue. Une video par compte et par
    passage. Ne leve jamais. -> le nombre de videos publiees."""
    if not _DIRECT_VERROU.acquire(False):
        return 0
    n = 0
    try:
        maintenant = time.time()
        dus = [x for x in direct_file() if x[0] <= maintenant]
        if not dus:
            return 0
        pub = load_published()
        dernier = {}
        for r in pub.values():
            if isinstance(r, dict) and r.get("direct") and r.get("publie_t"):
                dernier[r.get("compte")] = max(dernier.get(r.get("compte"), 0), float(r["publie_t"]))
        cfg = publisher.load_config()
        vus = set()
        for _t, nom, rec in dus:
            compte = rec.get("compte")
            if compte in vus or (not rec.get("maintenant")
                                 and time.time() - dernier.get(compte, 0) < DIRECT_ECART_S):
                continue
            vus.add(compte)
            try:
                r = instagram.publier_reel(compte, rec["video_url"], rec.get("texte") or "")
            except instagram.IGError as e:
                rec = dict(load_published().get(nom) or rec)
                rec["erreur"] = str(e)
                # Une panne de reseau (code 0) n'est pas un refus : on
                # reessaie au passage suivant sans compter l'essai.
                if e.code:
                    rec["essais"] = int(rec.get("essais") or 0) + 1
                    if rec["essais"] >= DIRECT_ESSAIS:
                        rec["status"] = "error"
                        rec["error"] = str(e)
                mark_published(nom, rec)
                continue
            except Exception as e:                              # noqa: BLE001
                rec = dict(load_published().get(nom) or rec)
                rec["erreur"] = f"{type(e).__name__}"
                mark_published(nom, rec)
                continue
            rec = dict(load_published().get(nom) or rec)
            rec.update(status="posted", ig_media=r["id"], lien=r.get("lien") or "",
                       publie_t=time.time(), publie_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
            rec.pop("erreur", None)
            mark_published(nom, rec)
            n += 1
            # Publiee : Instagram a sa copie, le fichier ne sert plus.
            try:
                publisher.r2_delete(cfg, rec["r2_key"])
                rec["r2_efface"] = True
                mark_published(nom, rec)
            except (publisher.PublishError, KeyError):
                pass
    except Exception:                                           # noqa: BLE001
        pass
    finally:
        _DIRECT_VERROU.release()
    return n


def direct_basculer(pseudo, actif):
    """Allume ou eteint la publication directe d'un compte. LE JOUR DU
    CHANGEMENT, le compteur de la journee suit le compte d'un canal a
    l'autre : sans ca, la serie repartirait de zero sur le nouveau canal et
    enverrait une DEUXIEME fois son nombre du jour. Ce qui est deja
    programme chez Buffer y reste et partira de la-bas."""
    pseudo = instagram.pseudo(pseudo)
    fiche = instagram.regler_direct(pseudo, actif)
    buffers = [x["id"] for x in canaux_buffer()
               if pseudo in (_pseudo(x.get("name")), _pseudo(x.get("displayName")))]
    jour = time.strftime("%Y-%m-%d")
    etats = auto_etats()
    for cle, e in list(etats.items()):
        if "|" not in cle or not isinstance(e, dict) or e.get("jour") != jour:
            continue
        cid, canal = cle.split("|", 1)
        vers = None
        if actif and canal in buffers:
            vers = f"{cid}|{DIRECT_PREFIXE}{pseudo}"
        elif not actif and canal == DIRECT_PREFIXE + pseudo and buffers:
            vers = f"{cid}|{buffers[0]}"
        if vers and (etats.get(vers) or {}).get("jour") != jour:
            auto_maj(vers, envoyees=int(e.get("envoyees") or 0),
                     programmes=list(e.get("programmes") or []), plan=list(e.get("plan") or []),
                     vu=1, resync=0)
    return fiche


def tour_instagram():
    """Le releve du jour des comptes branches. Dans la boucle de fond, au
    passage horaire : 99 fois sur 100 il ne fait que comparer une heure."""
    return instagram.tout_relever()


def _pseudo(h):
    """« @Polo.MakesApps », « instagram.com/polo.makesapps/ » -> « polo.makesapps »."""
    h = str(h or "").strip().lower().rstrip("/")
    h = h.rsplit("/", 1)[-1]
    return h.lstrip("@")


def canal_campagne(cam_id):
    """Le compte Buffer de la campagne, ou None s'il n'y est pas connecte."""
    if not cam_id:
        return None
    c = plateau.campaign(int(cam_id))
    voulu = _pseudo((c or {}).get("ig_handle"))
    if not voulu:
        return None
    for ch in canaux_buffer():
        if voulu in (_pseudo(ch.get("name")), _pseudo(ch.get("displayName"))):
            return ch
    return None


# Fonctionnalité ajoutée : validation avant publication (voir outils.py).
# Quand le réglage est allumé, rien ne part vers Buffer / Instagram sans un
# accord donné sur le téléphone ou sur la page Outils.
def publier(cid, name, *args, valide=False, **kw):
    if not valide and outils.validation_requise():
        kw.update(zip(("channel_id", "caption", "mode", "due_at", "garder", "maintenant"), args))
        outils.demander(cid, name, kw)
        raise publisher.PublishError("En attente de ta validation (téléphone ou page Outils).")
    return _publier_reel(cid, name, *args, **kw)


def _publier_reel(cid, name, channel_id=None, caption=None, mode="addToQueue", due_at=None,
                  garder=False, maintenant=False):
    """Envoie UNE video a Buffer. Retourne l'enregistrement, erreurs comprises
    (elles sont aussi inscrites dans published.json)."""
    path = find_output(cid, name)
    if not path:
        raise publisher.PublishError("Vidéo introuvable")
    cfg = publisher.load_config()
    cam = serie_campaign_id(cid)
    if not channel_id and cam:
        # Le compte de la campagne publie en direct : c'est par la que ca part.
        d = canal_direct((plateau.campaign(int(cam)) or {}).get("ig_handle"))
        if d:
            channel_id = d["id"]
    if not channel_id:
        ch = canal_campagne(cam)
        if ch:
            channel_id = ch["id"]
        elif cam:
            c = plateau.campaign(int(cam)) or {}
            h = c.get("ig_handle")
            raise publisher.PublishError(
                f"Le compte Instagram {'@' + _pseudo(h) if h else 'de la campagne'} "
                f"n'est pas connecté à Buffer." if h else
                "Aucun compte Instagram renseigné dans la campagne.")
        else:
            channel_id = cfg.get("default_channel_id")
    if not channel_id:
        raise publisher.PublishError("Aucun compte Instagram sélectionné")
    if caption is None:
        caption = draw_description(cid) or cfg.get("default_caption", "")
    try:
        if est_direct(channel_id):
            rec = direct_programmer(cfg, path, channel_id, caption, due_at,
                                    remixer.probe(str(path))[0])
        else:
            rec = publisher.publish_video(cfg, str(path), channel_id, caption=caption,
                                          mode=mode, due_at=due_at,
                                          duration=remixer.probe(str(path))[0])
    except publisher.PublishError as e:
        mark_published(name, {"status": "error", "error": str(e), "serie": cid,
                              "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
        raise
    rec["serie"] = cid
    rec["texte"] = caption
    if maintenant:
        rec["maintenant"] = 1         # un clic « Publier » : sans attendre l'ecart
    mark_published(name, rec)
    if rec.get("direct") and instagram._epoch(rec.get("due_at")) <= time.time() + 5:
        threading.Thread(target=tour_directs, daemon=True).start()
    # La video passe a « Posté ». En file d'attente, Buffer choisit le
    # creneau: on prend la date qu'il renvoie, a defaut celle du jour.
    try:
        when = jour_local(rec.get("due_at")) or time.strftime("%Y-%m-%d")
        plateau.mark_posted(path, when)
        # Une serie peut publier sur le compte d'une AUTRE campagne (light
        # mode sur les deux comptes Replit). La publication compte alors
        # pour la campagne du compte, pas pour celle de la serie: c'est
        # elle dont l'objectif du jour avance.
        cam = campagne_du_canal(channel_id)
        v = plateau.video_by_path(str(path))
        if cam and v and v.get("campaign_id") != cam:
            plateau.update_video(v["id"], {"campaign_id": cam})
    except Exception:                                   # noqa: BLE001
        pass
    # `garder` : la video publiee A LA MAIN reste sur le disque — on la
    # reposte souvent ailleurs (TikTok) juste apres.
    if not garder:
        effacer_local(path, cid)
    return rec


def jour_local(iso):
    """Date LOCALE d'un horodatage ISO de Buffer (toujours en UTC).

    Buffer renvoie « 2026-09-24T00:30:00Z » pour un post prevu a 20 h 30
    a Montreal: prendre les 10 premiers caracteres inscrivait la video au
    lendemain, et le compteur du jour en perdait deux tous les soirs."""
    from datetime import datetime
    try:
        return (datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
                .astimezone().strftime("%Y-%m-%d"))
    except (TypeError, ValueError):
        return ""


def effacer_local(path, cid):
    """Le .mp4 est chez Buffer: la copie locale ne sert plus.

    Sans ca, generer pour une autre serie obligeait a faire le tri dans des
    dizaines de videos deja parties. La ligne du pipeline, elle, reste: elle
    porte la date de publication et fait le compteur du jour."""
    try:
        p = Path(path)
        nom = p.name
        p.unlink(missing_ok=True)
        # Le lien physique dans « toutes les videos » et la miniature.
        (all_outputs_dir() / nom).unlink(missing_ok=True)
        base = serie_path(cid)
        if base:
            (Path(base) / "thumbs" / (nom + ".jpg")).unlink(missing_ok=True)
    except OSError:
        pass


def videos_non_envoyees(cid):
    """Videos de la serie encore sur le disque et jamais parties.

    Une coupure reseau laisse des .mp4 montes mais non publies: ils
    resservent au tour suivant au lieu d'etre regeneres pour rien (le
    fichier est efface des qu'il part chez Buffer)."""
    base = serie_path(cid)
    if not base:
        return []
    od = Path(remixer.output_dir(base, load_serie(cid)))
    if not od.exists():
        return []
    pub = load_published()
    return sorted(f.name for f in od.glob("*.mp4")
                  if (pub.get(f.name) or {}).get("status") in (None, "error"))


# `rattraper_echecs` et `menage_r2` tournent coup sur coup, dans le meme
# passage horaire, et interrogent Buffer sur LES MEMES comptes a quelques
# secondes d'intervalle. Trois appels par compte au lieu de deux.
#
# Dix minutes de cache partage suffisent a supprimer le doublon sans rien
# perimer: entre les deux taches il s'ecoule une seconde.
_ENTRETIEN = {}
ENTRETIEN_TTL = 600
ENTRETIEN_S = 86400         # rattrapage des echecs et menage de R2
ENTRETIEN_FICHIER = ROOT / ".buffer-entretien.json"


def _buffer_entretien(key, chan, quoi):
    """`quoi` = "rates" | "file" | "publies". Un seul appel par passage."""
    e = _ENTRETIEN.get(chan)
    if not e or time.time() - e["t"] > ENTRETIEN_TTL:
        e = {"t": time.time()}
        _ENTRETIEN[chan] = e
    if quoi not in e:
        try:
            if quoi == "rates":
                e[quoi] = publisher.buffer_posts_rates(key, chan)
            elif quoi == "file":
                e[quoi] = publisher.buffer_etat_file(key, chan)
            else:
                e[quoi] = publisher.buffer_posts_publies(key, chan)
        except publisher.PublishError:
            e[quoi] = set() if quoi != "file" else (0, [])
    return e[quoi]


def rattraper_echecs():
    """Repropose a Buffer les videos qu'Instagram a refusees.

    Instagram rejette parfois un media sans raison lisible (« issue with
    the media attached ») alors que les autres videos du meme lot passent.
    Le fichier est encore sur R2 — on ne l'efface qu'une fois la video
    publiee — donc il suffit de recreer un post avec la meme URL, a une
    heure libre. Deux essais au plus: au troisieme echec, c'est la video
    qui a un probleme, pas Buffer."""
    pub = load_published()
    candidats = [(n, r) for n, r in pub.items()
                 if r.get("post_id") and r.get("r2_key") and not r.get("r2_efface")
                 and int(r.get("essais") or 0) < 2]
    if not candidats:
        return 0
    cfg = publisher.load_config()
    key = cfg.get("buffer_api_key")
    rates, n = {}, 0
    # Un compte deconnecte fait echouer TOUT renvoi: on garde les essais
    # pour quand il sera reconnecte, au lieu de les bruler en deux tours.
    coupes = {x.get("id") for x in canaux_buffer() if x.get("isDisconnected")}
    for nom, rec in candidats:
        chan = rec.get("channel_id")
        if chan in coupes:
            continue
        if chan not in rates:
            rates[chan] = _buffer_entretien(key, chan, "rates")
        if rec["post_id"] not in rates[chan]:
            continue
        # Les heures deja prises ne servent qu'a REPLACER un post rate :
        # on ne les demande que s'il y en a un (avant : a chaque passage).
        if chan + "|h" not in rates:
            rates[chan + "|h"] = _buffer_entretien(key, chan, "file")[1]
        quand = auto_horaires(1, rates.get(chan + "|h") or [])
        if not quand:
            continue                      # plus de creneau: on reessaiera demain
        try:
            post = publisher.buffer_create_video_post(
                key, chan, rec["video_url"], rec.get("texte", ""),
                mode="customScheduled", due_at=quand[0])
        except publisher.PublishError as e:
            rec["erreur_rattrapage"] = str(e)
            mark_published(nom, rec)
            continue
        rates[chan + "|h"] = list(rates.get(chan + "|h") or []) + [quand[0]]
        rec["post_id"] = post.get("id")
        rec["due_at"] = post.get("dueAt") or quand[0]
        rec["essais"] = int(rec.get("essais") or 0) + 1
        rec["erreur_rattrapage"] = ""
        mark_published(nom, rec)
        n += 1
    return n


def publi_liens():
    """Le bas du guide de publication (02/12, « une fois que c'est setup,
    faut que les gens puissent connecter la campagne qu'ils veulent ») :
    chaque campagne active, le compte Buffer sur lequel ses series partent
    et combien par jour. Lu depuis la liste des comptes GARDEE (aucun appel
    a Buffer). Ni identifiant ni mot de passe : le nom et le pseudo seuls."""
    chans = canaux_buffer()
    ids = {x["id"] for x in chans}
    series = list_series()
    out = []
    for cp in plateau.campaigns():
        if cp.get("paused"):
            continue
        ses = []
        for sr in series:
            if str(sr.get("campaign_id") or "") != str(cp["id"]):
                continue
            c = load_serie(sr["id"]) or {}
            if c.get("paused"):
                continue
            comptes = [x.get("id") for x in comptes_serie(sr["id"], c) if x.get("id") in ids]
            ses.append({"id": sr["id"], "name": c.get("name") or sr["name"],
                        "auto_jour": int(c.get("auto_jour") or 0),
                        "demain": (c.get("auto_demain") or {}).get("n"),
                        "comptes": comptes})
        canal = canal_campagne(cp["id"])
        out.append({"id": cp["id"], "name": cp["name"],
                    "pseudo": _pseudo(cp.get("ig_handle")),
                    "canal": (canal or {}).get("id"), "series": ses})
    return {"campagnes": out,
            "comptes": [{"id": x["id"], "pseudo": _pseudo(x.get("name") or x.get("displayName"))}
                        for x in chans]}


def publi_relier(cam_id, chan_id):
    """Relie une campagne (et toutes ses series) a UN compte Buffer, d'un
    clic de la personne — c'est elle qui decide ou ca part en ligne.
    Meme regle que l'action `buffer` du Monteur : la campagne sans pseudo
    recoit celui du compte (c'est lui qui la relie, `canal_campagne`), et
    une serie qui ne le suivrait pas recoit le compte en `buffer_comptes`.
    Un compte qui existe deja n'a pas de warmup a faire : poser le pseudo
    ne doit pas lui allumer l'aura de 48 h (`_warmup_au_pseudo`)."""
    ch = next((x for x in canaux_buffer() if x.get("id") == chan_id), None)
    if not ch:
        raise ValueError("Ce compte n'est plus dans Buffer : revérifie la liste")
    cp = plateau.campaign(int(cam_id))
    if not cp:
        raise ValueError("Campagne introuvable")
    voulu = _pseudo(ch.get("name") or ch.get("displayName"))
    h = _pseudo(cp.get("ig_handle"))
    if not h:
        plateau.update_campaign(cp["id"], {"ig_handle": "@" + voulu})
        if not (cp.get("ig_warm_at") or "").strip():
            plateau.update_campaign(cp["id"], {"ig_warm_at": ""})
        h = voulu
    n = 0
    for sr in list_series():
        if str(sr.get("campaign_id") or "") != str(cp["id"]):
            continue
        c = load_serie(sr["id"])
        if not c:
            continue
        if h == voulu:
            c.pop("buffer_comptes", None)      # suit la campagne
        else:
            c["buffer_comptes"] = [ch["id"]]
        save_serie(c)
        n += 1
    return {"series": n, "pseudo": voulu}


def r2_explique(brut):
    """-> (phrase, etape du guide). R2 repond en XML d'Amazon (« 403 :
    <Code>SignatureDoesNotMatch</Code> ») : un etudiant ne sait pas
    laquelle des cinq valeurs est fausse. Le code d'erreur le dit, et le
    guide ouvre l'etape a refaire."""
    b = brut.lower()
    if "incomplète" in b:
        return brut, ""
    if "signaturedoesnotmatch" in b:
        return ("La Secret Access Key ne correspond pas à l'Access Key ID. "
                "Recolle-la (sans espace) ou crée un nouveau jeton.", "r2-jeton")
    if "invalidaccesskeyid" in b or "invalidargument" in b and "access key" in b:
        return ("L'Access Key ID n'est pas reconnu. Recolle-le, ou crée un "
                "nouveau jeton.", "r2-jeton")
    if "nosuchbucket" in b:
        return ("Aucun bucket ne porte ce nom sur ce compte. Recopie le nom "
                "exact du bucket.", "r2-bucket")
    if "accessdenied" in b or "403" in b and "unauthorized" in b:
        return ("Le jeton n'a pas le droit d'écrire. Recrée-le avec la "
                "permission « Object Read & Write ».", "r2-jeton")
    if "injoignable" in b and "publique" not in b:
        return ("Cloudflare ne répond pas à cet Account ID. Recopie-le depuis "
                "la page R2 (32 caractères).", "r2-activer")
    if "url publique" in b or "public" in b or "r2.dev" in b:
        return ("La vidéo est bien déposée, mais l'URL publique ne l'affiche "
                "pas. Active la « Public Development URL » du bucket et "
                "recopie son adresse (https://pub-…r2.dev).", "r2-public")
    return brut, ""


def menage_r2():
    """Efface du stockage les videos que Buffer a deja publiees.

    Buffer telecharge la video au moment de publier: avant ca, le fichier
    doit rester en ligne. Apres, il ne sert plus a rien et il compte dans
    les 10 Go gratuits de Cloudflare — 26 Mo par video, une dizaine par
    jour."""
    pub = load_published()
    a_faire = [(n, r) for n, r in pub.items()
               if r.get("r2_key") and r.get("post_id") and not r.get("r2_efface")]
    if not a_faire:
        return 0
    cfg = publisher.load_config()
    key = cfg.get("buffer_api_key")
    publies, n = {}, 0
    for nom, rec in a_faire:
        chan = rec.get("channel_id")
        if chan not in publies:
            publies[chan] = _buffer_entretien(key, chan, "publies")
        if rec["post_id"] not in publies[chan]:
            continue                      # pas encore publiee: on garde
        try:
            publisher.r2_delete(cfg, rec["r2_key"])
        except publisher.PublishError:
            continue
        rec["r2_efface"] = True
        mark_published(nom, rec)
        n += 1
    return n


def campagne_du_canal(channel_id):
    """Campagne dont le compte Instagram est ce compte Buffer (ou ce canal
    de publication directe), ou None."""
    if est_direct(channel_id):
        noms = {channel_id[len(DIRECT_PREFIXE):]}
    else:
        ch = next((x for x in canaux_buffer() if x.get("id") == channel_id), None)
        if not ch:
            return None
        noms = {_pseudo(ch.get("name")), _pseudo(ch.get("displayName"))} - {""}
    # DEUX CAMPAGNES PEUVENT PORTER LE MEME PSEUDO: un compte Instagram se
    # reutilise d'un deal au suivant (@hooknpolo etait a SomeSome, il est a
    # lovable). On rendait alors la premiere par ordre alphabetique, et si
    # c'etait l'ancienne — en pause — `auto_tour_serie` arretait tout avec
    # « Campagne en pause » pour une campagne qui ne publie plus depuis des
    # semaines. La campagne ACTIVE l'emporte; la pause ne compte que si
    # aucune active ne porte ce pseudo.
    repli = None
    for c in plateau.campaigns():
        if _pseudo(c.get("ig_handle")) in noms:
            if not c.get("paused"):
                return c["id"]
            if repli is None:
                repli = c["id"]
    return repli


# ------------------------------------------------------------------
# Envoi automatique quotidien vers Buffer
# ------------------------------------------------------------------
# Generer et publier sont INDEPENDANTS. « Generer » a la main n'envoie
# jamais rien. Une serie peut en plus fixer `auto_jour` = N: chaque jour,
# le plateau genere lui-meme N videos de cette serie et les met dans la
# file Buffer du compte de sa campagne. Buffer les etale selon son planning
# d'horaires.
#
# Tourne tant que le serveur est lance: un Mac eteint rattrape la journee
# au prochain demarrage (pas les jours manques — on ne publie pas 3 jours
# de retard d'un coup).
#
# Le compte « envoyees aujourd'hui » vit dans auto_buffer.json. Tant qu'il
# est sous N, chaque tour complete, dans la limite de la place libre dans
# la file Buffer (10 posts en attente sur le plan gratuit): une video qui ne
# pourrait pas y entrer n'est meme pas generee.
AUTO_FILE = ROOT / "auto_buffer.json"
AUTO_LOCK = threading.Lock()
# Posts qu'on accepte de laisser en attente chez Buffer.
#
# Le forfait GRATUIT n'en garde que 10 par compte, et c'est cette limite
# qui coutait le plus cher en appels d'API: la file restait pleine toute
# la journee, il fallait sans arret revenir voir si une place s'etait
# liberee. Sur un forfait payant la file est pratiquement illimitee
# (politique d'usage raisonnable, quelques milliers par compte), donc la
# journee entiere part en une fois et on ne redemande plus rien.
#
# SUIT DONC LE FORFAIT, ce n'est pas un reglage de confort: au-dela de la
# limite du compte Buffer refuse le post. 100 sur Essentials, 10 sur le
# gratuit — le compte est repasse au gratuit le 01/11, d'ou 10.
BUFFER_FILE_MAX = 10
# Mais on ne MONTE pas 100 videos d'affilee pour autant: `auto_tour_serie`
# garde le verrou de la serie pendant toute la fabrication, et une
# generation lancee a la main attendrait tout ce temps. Par lot, donc,
# comme avant — c'etait la file a 10 qui imposait cette taille, pas un
# choix: elle devient explicite.
AUTO_LOT_MAX = 10
AUTO_TOUR_S = 300          # un passage toutes les 5 minutes
# Fenetre de publication, heure locale du Mac. Les N videos du jour sont
# etalees regulierement entre ces deux heures. C'est le plateau qui fixe
# l'heure de chaque post (mode customScheduled), pas le planning de Buffer:
# ce planning ne se regle pas par l'API, et celui du compte n'avait que 2
# creneaux par jour pour un objectif de 10.
AUTO_DEBUT_H = 4
# 21 h et non plus minuit (demande du 06/11): un post de 23 h tombe quand
# le public dort. 25 posts tiennent encore a 41 min d'ecart en 17 h.
AUTO_FIN_H = 21            # 24 = minuit, donc dernier envoi possible a 23 h 59


def fin_auto(maintenant, fin_h=None):
    """Dernier instant ou un post peut partir aujourd'hui. `fin_h` : une
    serie peut finir plus tot que AUTO_FIN_H (`auto_fin_h`, Buzzy a 20 h)."""
    if fin_h is not None:
        try:
            h = max(1, min(int(fin_h), 24))
        except (TypeError, ValueError):
            h = None
        if h is not None:
            return (maintenant.replace(hour=23, minute=59, second=0, microsecond=0) if h >= 24
                    else maintenant.replace(hour=h, minute=0, second=0, microsecond=0))
    if AUTO_FIN_H >= 24:
        return maintenant.replace(hour=23, minute=59, second=0, microsecond=0)
    return maintenant.replace(hour=AUTO_FIN_H, minute=0, second=0, microsecond=0)


def fin_auto_txt():
    return "minuit" if AUTO_FIN_H >= 24 else f"{AUTO_FIN_H} h"
AUTO_PAUSE_ERREUR_S = 3600  # apres un echec, on ne reessaie pas avant 1 h
# ...SAUF si c'est le reseau qui a flanche. Une cle refusee ou un post
# invalide ne se reparent pas en reessayant: attendre une heure est sense.
# Une coupure de wifi, si — et la meme penalite d'une heure a transforme,
# le 15/10, une panne de DNS de l'apres-midi en douze videos non publiees.
# On repasse donc au tour suivant, dans cinq minutes.
AUTO_PAUSE_RESEAU_S = 300
# Ecart minimum entre deux posts du meme compte. Vingt minutes pour le
# PLAN du matin, qui a toute la journee devant lui; huit seulement pour le
# RATTRAPAGE, qui n'a plus que ce qu'il reste. Un seul chiffre pour les
# deux et le rattrapage echoue: c'est exactement ce qui faisait disparaitre
# deux a trois videos par jour (mesure plus bas, dans `recaler_plan`).
# 25 MINUTES, PARTOUT (25/11, « t'es sense garder un min de 25 min d'ecart
# entre chaque video anyways »). Le rattrapage a huit minutes existait pour
# ne pas perdre deux a trois videos par jour quand la file de 10 de Buffer
# repoussait les envois en fin de journee : la regle de l'utilisateur passe
# avant. Ce qui ne rentre plus avant l'heure de fin ne part pas ce jour-la —
# et en publication directe la journee entiere se monte des le matin, donc
# le cas ne se presente plus.
ECART_MINI = 25
ECART_RATTRAPAGE = 25


def auto_etats():
    try:
        return json.loads(AUTO_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


# Etat du jour PAR (serie, compte): cle "serie|compte". Une serie qui
# publie sur deux comptes a deux compteurs, et chaque compte recoit ses N
# videos (des videos differentes, generees pour lui).
def auto_maj(cle, **champs):
    with AUTO_LOCK:
        d = auto_etats()
        e = d.get(cle) or {}
        jour = time.strftime("%Y-%m-%d")
        if e.get("jour") != jour:              # nouveau jour: compteur a zero
            e = {"jour": jour, "envoyees": 0}
        e.update(champs)
        d[cle] = e
        tmp = AUTO_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(str(tmp), str(AUTO_FILE))
        return e


def auto_etat(cle):
    e = auto_etats().get(cle) or {}
    if e.get("jour") != time.strftime("%Y-%m-%d"):
        return {"jour": time.strftime("%Y-%m-%d"), "envoyees": 0}
    return e


def auto_horaires(n, prises=(), mini=ECART_MINI, debut_h=None, fin_h=None):
    """Heures de publication pour les `n` videos qui restent aujourd'hui.

    Entre maintenant (ou 4 h) et AUTO_FIN_H. Chaque video est posee au MILIEU
    du plus grand trou libre, en comptant les heures deja prises sur le
    compte (`prises`, posts programmes et deja publies).

    Un simple etalement regulier suffisait tant que le lot partait d'un
    coup. Mais quand la file Buffer est pleine, le reste part une ou deux
    heures plus tard et se re-etalait sur la journee entiere, sans voir les
    heures deja reservees: mesure le 24/09, deux posts a 11 h 00 et 11 h 10,
    deux autres a 19 h 32 et 19 h 35.

    Liste vide passe 23 h 29: on ne tasse pas les posts restants dans la
    derniere demi-heure, la journee est perdue.

    `mini` est l'ecart minimum accepte. Le plan du matin le veut large
    (ECART_MINI), un rattrapage de fin de journee s'en contente de peu
    (ECART_RATTRAPAGE): mieux vaut deux posts a huit minutes d'ecart
    qu'une video jamais partie."""
    from datetime import datetime, timedelta, timezone
    maintenant = datetime.now().astimezone()
    # `debut_h`: une serie peut commencer plus tard que AUTO_DEBUT_H
    # (`auto_debut_h`, Buzzy a 5 h). Jamais plus tot: la fin reste commune.
    h0 = AUTO_DEBUT_H if debut_h is None else max(0, min(int(debut_h), 23))
    debut = maintenant.replace(hour=h0, minute=0, second=0, microsecond=0)
    fin = fin_auto(maintenant, fin_h)
    debut = max(debut, maintenant + timedelta(minutes=10))
    if n <= 0 or fin - debut < timedelta(minutes=mini + 10):
        return []

    # Bornes du jour + heures deja prises a l'interieur.
    points = [debut, fin]
    for p in prises:
        t = jour_local_dt(p)
        if t and debut < t < fin:
            points.append(t)
    points.sort()

    out = []
    for _ in range(n):
        i = max(range(len(points) - 1), key=lambda k: points[k + 1] - points[k])
        trou = points[i + 1] - points[i]
        # Au milieu du trou, a un quart d'ecart pres: deux journees de suite
        # ne tombent pas aux memes minutes.
        if trou < timedelta(minutes=mini):
            break              # plus de place: deux posts colles ne servent a rien
        t = points[i] + trou / 2 + trou * random.uniform(-0.15, 0.15)
        points.insert(i + 1, t)
        out.append(t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
    out.sort()
    return out


def recaler_plan(plan, mini=ECART_RATTRAPAGE, fin_h=None):
    """Le plan du jour, creneaux depasses REPOUSSES — jamais jetes.

    Un creneau dont l'heure est passee (file Buffer pleine pendant ce
    temps-la, ou dix minutes de montage) etait avant simplement supprime,
    la video comptant sur un creneau recalcule plus tard. Mais en fin de
    journee il n'y a plus de place a recalculer: la fenetre 4 h - minuit
    tient 26 posts a 46 minutes d'ecart, et `auto_horaires` refuse de
    descendre sous ECART_MINI. Chaque creneau rate le matin etait donc
    perdu pour de bon. Mesure le 06/10 a 13 h 43: 21 envoyees sur 26,
    3 creneaux au plan, 2 videos envolees avant meme la fin de l'apres-midi.

    On repousse donc: le creneau depasse part dans cinq minutes, le
    suivant `mini` minutes apres, et ainsi de suite. Les creneaux encore
    a venir ne bougent pas, sauf si la cascade les atteint. Un post de
    rattrapage peut tomber pres d'un post deja programme par Buffer: on
    l'accepte, une video qui part cinq minutes trop tot vaut mieux qu'une
    video qui ne part pas.

    Ce qui depasse AUTO_FIN_H est perdu — la, c'est vraiment la journee qui
    est finie."""
    from datetime import datetime, timedelta, timezone
    maintenant = datetime.now().astimezone()
    fin = fin_auto(maintenant, fin_h)
    t_min = maintenant + timedelta(minutes=5)
    sortie = []
    for h in sorted(plan):
        t = jour_local_dt(h)
        if t is None:
            continue
        t = max(t, t_min)
        if t > fin:
            break
        sortie.append(t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        t_min = t + timedelta(minutes=mini)
    return sortie


def a_venir(heures):
    """Celles de ces heures qui sont encore dans le futur, triees."""
    out = [t for t in (jour_local_dt(h) for h in heures)
           if t and t.timestamp() > time.time()]
    return sorted(out)


def prochaine_place(prises):
    """Quand une place se liberera dans la file Buffer (horodatage unix).

    C'est l'heure du prochain post deja programme, plus une minute: des
    que Buffer l'a publie, il reste neuf en attente et on peut en pousser
    un. Sans post a venir (file pleine de posts passes, ce qui ne devrait
    pas arriver), on retente dans un quart d'heure plutot que de ne plus
    jamais revenir."""
    futurs = [t for t in (jour_local_dt(h) for h in prises)
              if t and t.timestamp() > time.time()]
    return (min(futurs).timestamp() + 60) if futurs else (time.time() + 900)


def datetime_now_plus(minutes):
    from datetime import datetime, timedelta
    return datetime.now().astimezone() + timedelta(minutes=minutes)


def jour_local_dt(iso):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone()
    except (TypeError, ValueError):
        return None


def comptes_serie(cid, c=None):
    """Comptes Buffer sur lesquels la serie publie.

    `buffer_comptes` (ids Buffer) si la serie en a choisi; sinon le compte
    de sa campagne. Un compte choisi puis deconnecte de Buffer est ignore."""
    c = c or load_serie(cid) or {}
    chans = {x["id"]: x for x in canaux_buffer()}
    # Un compte dont la publication DIRECTE est allumee passe par elle, qu'il
    # soit aussi dans Buffer ou non (voir `canal_direct`).
    direct = lambda ch: canal_direct(ch.get("name") or ch.get("displayName")) or ch
    choisis = []
    for i in (c.get("buffer_comptes") or []):
        if est_direct(i):
            d = canal_direct(i[len(DIRECT_PREFIXE):])
            if d:
                choisis.append(d)
        elif i in chans:
            choisis.append(direct(chans[i]))
    if c.get("buffer_comptes"):
        return choisis
    cam = serie_campaign_id(cid)
    if cam:
        d = canal_direct((plateau.campaign(int(cam)) or {}).get("ig_handle"))
        if d:
            return [d]
    ch = canal_campagne(cam)
    return [ch] if ch else []


def auto_bloquant(cid, c=None):
    """Ce qui empeche tout envoi auto de cette serie, ou None."""
    c = c or load_serie(cid)
    if not c:
        return "Série introuvable"
    if c.get("paused"):
        return "Série mise de côté"
    # Campagne en pause: le deal est suspendu, ses series n'envoient plus.
    cam = serie_campaign_id(cid)
    camp = plateau.campaign(int(cam)) if cam else None
    if camp and camp.get("paused"):
        return "Campagne en pause"
    if not [d for d in c.get("descriptions", []) if d.strip()]:
        return "Aucune légende Instagram"
    if not comptes_serie(cid, c):
        # Distinguer « rien de choisi » de « Buffer n'a pas repondu ».
        # Quand l'API est coupee, la liste des comptes revient VIDE et le
        # plateau accusait un reglage: le 13/10 il affichait « Aucun
        # compte Buffer choisi » alors que le quota d'API etait a zero,
        # ce qui envoie chercher le probleme a l'oppose de sa cause.
        return _CANAUX.get("erreur") or "Aucun compte Buffer choisi"
    return None


def auto_jour_effectif(cid, c=None):
    """Nombre de videos a envoyer AUJOURD'HUI.

    Changer le chiffre en cours de journee ne doit rien ajouter a la
    journee deja lancee: la nouvelle valeur est rangee dans `auto_demain`
    avec sa date, et prend le relais le lendemain. Tant que rien n'est
    parti dans la journee, le changement s'applique tout de suite — c'est
    le cas du reglage qu'on vient de poser."""
    c = c or load_serie(cid) or {}
    dem = c.get("auto_demain")
    if isinstance(dem, dict) and dem.get("depuis") and dem["depuis"] < time.strftime("%Y-%m-%d"):
        c["auto_jour"] = int(dem.get("n") or 0)
        c.pop("auto_demain", None)
        save_serie(c)
    monter_palier(c)
    return int(c.get("auto_jour") or 0), c


def monter_palier(c):
    """Monte l'objectif d'un cran par jour, jusqu'a son plafond.

    On ne passe pas de 0 a 27 videos par jour du jour au lendemain: un
    compte qui multiplie son rythme d'un coup se fait remarquer. Trois
    champs suffisent — `auto_pas` (le cran), `auto_plafond` (ou s'arreter)
    et `auto_palier_jour` (le dernier jour applique).

    LE RATTRAPAGE COMPTE LES JOURS, pas les passages. Si le Mac reste
    eteint trois jours, on monte de trois crans au reveil et pas d'un
    seul: le palier suit le calendrier, pas la disponibilite de la
    machine. Il s'arrete net au plafond.

    Appele depuis `auto_jour_effectif`, donc APRES la promotion de
    `auto_demain`: un chiffre pose a la main l'emporte sur le palier du
    jour, sinon regler la valeur ne servirait a rien."""
    pas = int(c.get("auto_pas") or 0)
    plafond = int(c.get("auto_plafond") or 0)
    if pas <= 0 or plafond <= 0:
        return
    aujourd = time.strftime("%Y-%m-%d")
    depuis = c.get("auto_palier_jour") or ""
    if depuis == aujourd:
        return
    if not depuis:                       # premier jour: on ne monte pas
        c["auto_palier_jour"] = aujourd
        save_serie(c)
        return
    jours = _jours_entre(depuis, aujourd)
    if jours <= 0:
        return
    n = min(plafond, int(c.get("auto_jour") or 0) + pas * jours)
    c["auto_jour"] = n
    c["auto_palier_jour"] = aujourd
    # Arrive au plafond, le palier n'a plus de raison d'etre: on le
    # retire pour que le chiffre cesse de bouger tout seul.
    if n >= plafond:
        c.pop("auto_pas", None)
        c.pop("auto_plafond", None)
        c.pop("auto_palier_jour", None)
    save_serie(c)


def _jours_entre(a, b):
    from datetime import date
    try:
        ya, ma, da = (int(x) for x in a.split("-"))
        yb, mb, db = (int(x) for x in b.split("-"))
        return (date(yb, mb, db) - date(ya, ma, da)).days
    except (ValueError, TypeError):
        return 0


def auto_envoyees_aujourdhui(cid, c=None):
    return sum(auto_etat(f"{cid}|{ch['id']}").get("envoyees") or 0
               for ch in comptes_serie(cid, c))


def auto_tour_serie(cid):
    n_jour, c = auto_jour_effectif(cid)
    if n_jour <= 0:
        return
    bloque = auto_bloquant(cid, c)
    if bloque:
        auto_maj(cid, erreur=bloque, erreur_t=time.time())
        return
    auto_maj(cid, erreur="")
    cfg = publisher.load_config()
    for ch in comptes_serie(cid, c):
        cle = f"{cid}|{ch['id']}"
        # Une campagne en pause ne publie plus sur SON compte, meme depuis
        # une serie d'une autre campagne.
        cam = campagne_du_canal(ch["id"])
        camp = plateau.campaign(int(cam)) if cam else None
        if camp and camp.get("paused"):
            auto_maj(cle, attente="Campagne en pause")
            continue
        # COMPTE DECONNECTE DE BUFFER: Buffer ACCEPTE encore les posts,
        # puis chacun echoue a l'heure dite (« Buffer has lost authorization
        # to post on your behalf »). Le 11/11, huit videos de Voyager sont
        # parties dans le vide, puis rattraper_echecs les a renvoyees et
        # chaque renvoi a echoue aussi. Seul un humain peut reconnecter le
        # compte (connexion Instagram) — on attend, on ne gaspille rien.
        if ch.get("direct") and (instagram.compte(ch["name"]) or {}).get("erreur"):
            # La cle du compte ne marche plus : inutile de monter des videos
            # qui resteraient en file.
            auto_maj(cle, erreur=f"@{ch['name']} : " + instagram.compte(ch["name"])["erreur"],
                     erreur_t=time.time())
            continue
        if ch.get("isDisconnected"):
            auto_maj(cle, erreur=f"@{ch.get('name')} est déconnecté de Buffer — "
                                 "reconnecte le compte dans Buffer", erreur_t=time.time())
            continue
        # Reconnecte: on efface le message ET sa pause d'une heure, sinon
        # il restait affiche jusqu'au lendemain sur un compte qui marche.
        if "déconnecté de Buffer" in (auto_etat(cle).get("erreur") or ""):
            auto_maj(cle, erreur="", erreur_t=0)
        etat = auto_etat(cle)
        reste = n_jour - int(etat.get("envoyees") or 0)
        if reste <= 0:
            continue
        pause = (AUTO_PAUSE_RESEAU_S if etat.get("reseau")
                 else AUTO_PAUSE_ERREUR_S)
        if etat.get("erreur_t") and time.time() - etat["erreur_t"] < pause:
            continue
        # LA FILE NE SE VIDE PAS TOUTE SEULE ENTRE DEUX POSTS.
        #
        # Quand les 10 places de Buffer sont prises, la suivante ne se
        # libere qu'au moment ou Buffer publie — une heure plus tard en
        # moyenne. Redemander l'etat toutes les 5 minutes entre-temps
        # coutait 240 appels par jour pour 240 fois la meme reponse, sur
        # un quota de 3000 PAR 30 JOURS (100 par jour). C'est ce qui a
        # vide le seau le 12/10 et coupe huit jours de publication.
        #
        # On sait quand une place se libere: c'est l'heure du prochain
        # post deja programme. On attend jusque-la.
        if etat.get("prochain") and time.time() < etat["prochain"]:
            continue
        # L'ETAT DE LA FILE SE DEDUIT, IL NE SE REDEMANDE PAS.
        #
        # On connait chaque heure qu'on a programmee (`programmes`): ce qui
        # est encore a venir est exactement ce qui occupe la file Buffer.
        # Le redemander coutait DEUX appels par place liberee — un pour
        # constater la place, un pour reconstater au tour suivant que la
        # file est pleine. Sur le forfait gratuit (file de 10, donc quinze
        # places liberees une par une pour 25 videos) ca faisait une
        # trentaine d'appels par jour sur un budget de cent.
        #
        # On interroge Buffer UNE fois par jour et par compte, au premier
        # tour: des posts peuvent avoir ete programmes a la main ou rester
        # d'hier, et c'est la seule chose que le journal ne peut pas
        # savoir. Et on recale apres un echec, qui est justement le cas ou
        # le journal a pu deriver de la realite.
        journal = list(etat.get("programmes") or [])
        # En direct, la file est la notre : le journal EST la verite.
        file_max = DIRECT_FILE_MAX if ch.get("direct") else BUFFER_FILE_MAX
        if ch.get("direct") or (etat.get("vu") and not etat.get("resync")):
            prises = journal
            en_attente = len(a_venir(journal))
        else:
            try:
                en_attente, prises = publisher.buffer_etat_file(cfg["buffer_api_key"], ch["id"])
            except publisher.PublishError as e:
                # L'etat de la file est un CONFORT: il sert a savoir s'il
                # reste de la place et a eviter deux posts colles. Quand il
                # est refuse pour economiser le budget, on ne doit surtout
                # pas arreter de publier pour autant — ce serait se tirer
                # dans le pied. On repart du plan deja calcule, qui contient
                # justement les heures a respecter.
                # Sans plan non plus (premier tour du jour), on part du
                # JOURNAL : ce qu'on a programme et qui est encore a venir
                # occupe la file. Avant, on s'arretait — le 19/11, Buzzy
                # n'a rien envoye de la journee pour un budget a 264/2000.
                if "budget" not in str(e).lower():
                    auto_maj(cle, erreur=str(e), erreur_t=time.time(),
                             reseau=isinstance(e, publisher.ReseauError))
                    continue
                en_attente = len(a_venir(journal))
                prises = list(etat.get("plan") or []) or journal
                auto_maj(cle, attente="Budget serré — file non vérifiée")
            else:
                # Le journal repart de ce que Buffer dit VRAIMENT. Ce qui
                # est encore a venir est ce qui attend; ce qui est passe
                # est deja publie et ne tient plus de place.
                journal = [t.isoformat() for t in a_venir(prises)]
                auto_maj(cle, vu=1, resync=0, programmes=journal)
        libre = file_max - en_attente
        # PLAN DE LA JOURNEE, calcule une seule fois.
        #
        # La file Buffer ne garde que 10 posts: les videos suivantes ne
        # partent qu'une fois de la place liberee, en fin de journee. En
        # recalculant « le plus grand trou libre » a ce moment-la, les
        # dernieres se tassaient toutes le soir — mesure le 29/09: six
        # posts entre 21 h 23 et 22 h 53. Le plan, lui, repartit les N
        # videos du jour d'un bout a l'autre et chaque envoi prend le
        # prochain creneau prevu, meme des heures plus tard.
        plan = [h for h in (etat.get("plan") or []) if jour_local(h) == time.strftime("%Y-%m-%d")]
        plan = recaler_plan(plan, fin_h=c.get("auto_fin_h"))
        if len(plan) < reste:
            # Plan vide = premier tour de la journee: on etale largement.
            # Plan deja entame = on complete ce qui manque, et la il faut
            # accepter de serrer, sinon la fin de journee ne rentre plus.
            plan += auto_horaires(reste - len(plan), list(prises) + plan,
                                  mini=ECART_RATTRAPAGE if plan else ECART_MINI,
                                  debut_h=c.get("auto_debut_h"),
                                  fin_h=c.get("auto_fin_h"))
            plan.sort()
        auto_maj(cle, plan=plan)
        n = min(reste, libre, len(plan), AUTO_LOT_MAX)
        if n <= 0 and libre > 0:
            auto_maj(cle, attente=f"Plus de créneau avant {fin_auto_txt()}")
            continue
        if n <= 0:
            # File pleine: pas une erreur, Buffer va publier et liberer de
            # la place. On revient quand ce sera fait, pas avant.
            auto_maj(cle, erreur="", attente="File Buffer pleine",
                     prochain=prochaine_place(prises))
            continue
        auto_maj(cle, prochain=0)          # il reste de la place: on suit
        if not claim_serie(cid):
            return                           # une generation manuelle tourne
        try:
            auto_maj(cle, en_cours=True, erreur="", attente="", reseau=False)
            # Des videos deja sur le disque et jamais parties (coupure
            # reseau au tour precedent): on les envoie AVANT d'en fabriquer
            # de nouvelles, sinon elles s'accumulent pour rien.
            restes = videos_non_envoyees(cid)[:n]
            made = restes + list(generer_serie(cid, c, n - len(restes)))
            register_made(cid, made)
            for name in made:
                # Fichier disparu entre-temps (« Tout supprimer » pendant
                # le lot): on le saute, sans arreter les autres ni mettre
                # la serie en pause pour une heure.
                if not find_output(cid, name):
                    continue
                # L'heure est calculee ICI, pas avant la generation: monter
                # dix videos prend plus de dix minutes, et le premier
                # creneau prevu etait deja passe quand on l'envoyait
                # (« Scheduled time must be in the future »).
                # Prochain creneau du plan, repousse s'il est deja passe
                # (le montage a pris plus longtemps que prevu).
                plan = recaler_plan(plan, fin_h=c.get("auto_fin_h"))
                if not plan:
                    auto_maj(cle, attente=f"Plus de créneau avant {fin_auto_txt()}")
                    break
                quand = [plan.pop(0)]
                auto_maj(cle, plan=plan)
                try:
                    publier(cid, name, channel_id=ch["id"],
                            mode="customScheduled", due_at=quand[0])
                    e = auto_etat(cle)
                    journal.append(quand[0])
                    auto_maj(cle, envoyees=int(e.get("envoyees") or 0) + 1,
                             dernier=time.strftime("%H:%M"),
                             programmes=journal)
                except publisher.PublishError as err:
                    # Un echec perime le journal: on ne sait plus ce que
                    # Buffer a vraiment pris. `resync` fait redemander
                    # l'etat reel au prochain tour — c'est la seule
                    # occasion ou ca vaut un appel.
                    auto_maj(cle, erreur=str(err), erreur_t=time.time(),
                             resync=1,
                             reseau=isinstance(err, publisher.ReseauError))
                    break
        except Exception as err:                            # noqa: BLE001
            auto_maj(cle, erreur=f"Génération : {err}", erreur_t=time.time())
        finally:
            # LA PLACE SUIVANTE SE CALCULE ICI, SANS RIEN REDEMANDER.
            # On vient de remplir la file: si elle est pleine, la place
            # suivante se libere a la premiere de nos heures a venir.
            # Avant il fallait un tour de plus, et un appel de plus, pour
            # le decouvrir — un appel par place liberee, quinze par jour
            # sur une file de dix.
            suite = a_venir(journal)
            if len(suite) >= file_max:
                auto_maj(cle, attente="File Buffer pleine",
                         prochain=suite[0].timestamp() + 60)
            auto_maj(cle, en_cours=False)
            release_serie(cid)


# ------------------------------------------------------------------
# Classement Discord
# ------------------------------------------------------------------
# Le suivi de l'argent reste MANUEL et le restera: les gens envoient une
# capture dans le groupe, on verifie, on renomme le membre « Marc 1240$ ».
# Ce renommage est la seule source — il n'y a pas de seconde liste a tenir
# a jour, donc rien a reconcilier le jour ou les deux divergent.
_CLASSEMENT = {"t": 0.0, "lignes": [], "sans": 0, "erreur": "", "jours": 0}

# Historique des montants, une photo par jour. Le pseudo ne porte que le
# total du moment: sans ces photos, « combien il a monte cette semaine »
# est impossible a repondre. Range a part de publish_config.json, qui
# contient des secrets et n'a pas a grossir d'un journal.
CLASSEMENT_HIST = ROOT / "classement_historique.json"
# Le branchement du bot se fait dans un FICHIER TEXTE, pas dans l'app: le
# classement se lit dans Discord, il n'a aucune raison d'occuper un ecran
# ici. Trois lignes a remplir une fois. Le programme, lui, n'ecrit que son
# etat (identifiant du message, date du dernier envoi) dans
# publish_config.json — jamais dans ce fichier-ci, qui reste a l'utilisateur.
CLASSEMENT_CONF = ROOT / "discord.txt"
MODELE_CONF = """# Classement Discord — remplis les trois lignes, garde le reste.
#
# jeton   : portail Discord > ton application > Bot > Reset Token
#           (coche aussi SERVER MEMBERS INTENT sur la meme page)
# serveur : clic droit sur le serveur > Copy Server ID
# salon   : clic droit sur le salon    > Copy Channel ID
#           (Discord > Settings > Advanced > Developer Mode pour les voir)
#
# titre et chaque_jour sont facultatifs.

jeton =
serveur =
salon =
titre = Classement
chaque_jour = oui
"""


def classement_conf():
    """Les reglages du bot, lus dans discord.txt a chaque fois.

    Relu a chaque appel et jamais mis en cache: corriger une faute de
    frappe dans le fichier doit prendre effet sans redemarrer le serveur."""
    if not CLASSEMENT_CONF.exists():
        try:
            CLASSEMENT_CONF.write_text(MODELE_CONF, "utf-8")
            os.chmod(str(CLASSEMENT_CONF), 0o600)   # il contiendra un jeton
        except OSError:
            pass
        return {}
    out = {}
    try:
        for ligne in CLASSEMENT_CONF.read_text("utf-8").splitlines():
            ligne = ligne.strip()
            if not ligne or ligne.startswith("#") or "=" not in ligne:
                continue
            cle, _, val = ligne.partition("=")
            out[cle.strip().lower()] = val.strip()
    except OSError:
        return {}
    return out
HIST_JOURS = 120


def hist_charger():
    try:
        d = json.loads(CLASSEMENT_HIST.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def hist_noter(lignes):
    """Photo du jour. Ecrite sous l'IDENTIFIANT Discord, pas sous le nom:
    c'est la seule cle qui survit a un renommage — et renommer, c'est
    precisement ce qu'on fait pour mettre un montant a jour."""
    h = hist_charger()
    h[jour_courant()] = {l["id"]: l["montant"] for l in lignes if l.get("id")}
    for vieux in sorted(h)[:-HIST_JOURS]:
        h.pop(vieux, None)
    tmp = CLASSEMENT_HIST.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(h, ensure_ascii=False, indent=1), "utf-8")
    os.replace(str(tmp), str(CLASSEMENT_HIST))


def hist_base_semaine():
    """(montants d'avant, nombre de jours de recul). (None, 0) si on n'a
    rien a comparer.

    On vise sept jours: la photo la plus recente datant d'au moins une
    semaine — et non « celle du lundi », un classement ouvert un mercredi
    n'aurait rien a montrer pendant cinq jours.

    Tant que l'historique n'est pas assez profond, on se rabat sur la plus
    ANCIENNE photo disponible et on dit de combien de jours il s'agit.
    Attendre une semaine entiere avant d'afficher quoi que ce soit, c'est
    une semaine ou la colonne la plus motivante du tableau reste vide."""
    from datetime import date, timedelta
    h = hist_charger()
    if not h:
        return None, 0
    aujourdhui = date.today()
    limite = (aujourdhui - timedelta(days=7)).isoformat()
    passees = sorted(j for j in h if j <= limite)
    choisi = passees[-1] if passees else min(h)
    try:
        jours = (aujourdhui - date.fromisoformat(choisi)).days
    except ValueError:
        return None, 0
    if jours < 1:
        return None, 0                    # une seule photo, celle du jour
    return h[choisi], jours


def jour_courant():
    """Date locale, pour ne publier qu'une fois par jour."""
    return time.strftime("%Y-%m-%d")


def classement_lignes(frais=False):
    """(classement, nombre de membres sans montant). Garde 2 min.

    Lire les membres coute un appel par millier: inutile de le refaire a
    chaque ouverture de la vue, le pseudo d'un membre ne change pas dix
    fois par minute."""
    conf = classement_conf()
    tok = conf.get("jeton") or ""
    guild = conf.get("serveur") or ""
    if not (tok and guild):
        raise classement.ClassementError("Jeton du bot ou identifiant du serveur manquant")
    if not frais and time.time() - _CLASSEMENT["t"] < 120:
        if _CLASSEMENT["erreur"]:
            raise classement.ClassementError(_CLASSEMENT["erreur"])
        return _CLASSEMENT["lignes"], _CLASSEMENT["sans"]
    try:
        gens = classement.membres(tok, guild)
    except classement.ClassementError as e:
        _CLASSEMENT.update(t=time.time(), erreur=str(e))
        raise
    lignes = classement.classer(gens)
    hist_noter(lignes)
    base, jours = hist_base_semaine()
    _CLASSEMENT["jours"] = jours
    for l in lignes:
        avant = (base or {}).get(l["id"])
        # None = pas de photo d'il y a une semaine, ou personne absente a
        # l'epoque. Zero serait un mensonge: on ne sait pas, on ne dit rien.
        l["semaine"] = None if avant is None else round(l["montant"] - avant, 2)
    _CLASSEMENT.update(t=time.time(), lignes=lignes,
                       sans=len(gens) - len(lignes), erreur="")
    return lignes, len(gens) - len(lignes)


def publier_classement(frais=True):
    """Ecrit (ou modifie) le tableau dans le salon. Renvoie le nombre de
    lignes publiees."""
    conf = classement_conf()
    salon = conf.get("salon") or ""
    if not salon:
        raise classement.ClassementError(
            f"Salon non renseigné dans {CLASSEMENT_CONF.name}")
    lignes, sans = classement_lignes(frais=frais)
    cfg = publisher.load_config()
    titre = conf.get("titre") or "Classement"
    png = carte_classement(lignes, sans, titre, conf.get("serveur"), conf["jeton"],
                           _CLASSEMENT.get("jours") or 7)
    if png:
        mid = classement.publier_image(conf["jeton"], salon, png,
                                       cfg.get("discord_message"))
    else:
        # Sans AppKit (hors macOS), le tableau en texte fait le travail.
        mid = classement.publier(conf["jeton"], salon,
                                 classement.tableau(lignes, titre),
                                 cfg.get("discord_message"))
    # Relu APRES l'appel reseau: la configuration a pu changer entre-temps
    # (l'interface ecrit dans le meme fichier).
    cfg = publisher.load_config()
    cfg["discord_message"] = mid
    cfg["discord_jour"] = jour_courant()
    publisher.save_config(cfg)
    return len(lignes)


def carte_classement(lignes, sans, titre, guild, jeton, jours=7):
    """La carte en image, avec les vraies photos de profil.

    Les avatars sont telecharges a chaque fois: ils changent, et quinze
    petites images ne coutent rien a cote de la lecture des membres. Un
    avatar qui ne repond pas laisse une pastille a l'initiale, jamais un
    trou — et surtout n'empeche pas la carte de sortir."""
    if not carte.disponible():
        return None
    avatars = {}
    for l in lignes[:carte.MAX_LIGNES]:
        u = classement.url_avatar(l, guild)
        if u:
            octets = classement.telecharger(u)
            if octets:
                avatars[l["id"]] = octets
    from datetime import datetime
    # Pas de decompte des zeros ni des non-declares: c'est un classement,
    # il met en avant ceux qui vendent — pas un releve de qui ne vend pas.
    pied = datetime.now().strftime("Mis à jour le %d/%m à %H:%M")
    return carte.rendre(lignes, str(ROOT / ".classement.png"), titre,
                        "Montants déclarés · mis à jour chaque jour", pied,
                        avatars, jours=jours)


# ------------------------------------------------------------------
# Prospection Reddit
# ------------------------------------------------------------------
# Seuils demandes: 500 $/mois pour du non-parle, 800 $ des qu'il faut
# parler face camera. Au-dessous, l'annonce ne vaut pas le temps d'y
# repondre.
SEUIL_SIMPLE = 500
SEUIL_PARLE = 800
# Deux semaines: une annonce de dix jours peut encore etre ouverte, et
# mieux vaut en ecarter une a la main que de ne jamais la voir.
FENETRE_H = 336
REDDIT_TOUR_S = 10800         # un passage toutes les trois heures: trois
                              # appels a chaque fois, vingt-quatre par jour
_REDDIT = {"t": 0.0, "erreur": "", "dernier": 0.0}


def brouillon(p):
    """Le message propose, en anglais: les annonces le sont.

    Ecrit mais JAMAIS envoye. L'utilisateur le relit, le corrige, et c'est
    lui qui appuie — on ne poste rien a sa place sur un compte qui porte
    son nom."""
    quoi = "talking-head" if p.get("parle") else "short-form"
    return (f"Hey — saw your post about {quoi} UGC.\n\n"
            "I'm a UGC creator, I shoot and edit everything myself and can "
            "turn around a batch quickly. Happy to send samples that match "
            "what you're after.\n\n"
            "What's the volume you're looking for per month?")


def tour_reddit():
    """Un passage de prospection. Ne leve jamais: la boucle de fond ne doit
    pas s'arreter parce que Reddit a eu un hoquet."""
    if INSTALLEE:
        # La prospection est celle de Tilio : la page est cachee chez les
        # etudiants (02/12), leur Mac n'a pas a lire Reddit toutes les 3 h.
        return 0
    if time.time() - _REDDIT["t"] < REDDIT_TOUR_S:
        return 0
    _REDDIT["t"] = time.time()
    try:
        trouves = reddit.scruter(heures=FENETRE_H, seuil_simple=SEUIL_SIMPLE,
                                 seuil_parle=SEUIL_PARLE)
    except Exception as e:                              # noqa: BLE001
        _REDDIT["erreur"] = str(e)
        return 0
    n = 0
    for t in trouves:
        try:
            if plateau.ajouter_prospect(t):
                n += 1
        except Exception:                               # noqa: BLE001
            pass
    _REDDIT.update(erreur="", dernier=time.time())
    return n


def tour_classement():
    """Une mise a jour par jour, si elle est demandee."""
    conf = classement_conf()
    if not (conf.get("jeton") and conf.get("serveur") and conf.get("salon")):
        return
    if (conf.get("chaque_jour") or "oui").lower() in ("non", "no", "0", "false"):
        return
    if publisher.load_config().get("discord_jour") == jour_courant():
        return
    publier_classement(frais=True)


def _brief_n(c):
    """Combien de lignes le brief contient, 0 s'il n'y en a pas."""
    try:
        return int((json.loads(c.get("brief_json") or "") or {}).get("n") or 0)
    except (TypeError, ValueError):
        return 0


# Le nombre de posts en attente, pour l'AFFICHAGE seulement.
#
# L'onglet « Publier » le demandait a Buffer a chaque ouverture: cinquante
# allers-retours dans l'interface faisaient cinquante appels d'API, pour
# un chiffre qui ne bouge qu'a chaque publication. Deux minutes de cache
# suffisent a le rendre gratuit sans qu'il paraisse perime.
#
# `auto_tour_serie` ne passe PAS par ici: lui doit savoir exactement
# combien de place il reste au moment ou il pousse un post.
_FILE_CACHE = {}
FILE_CACHE_S = 120


def file_deduite(chan):
    """Les posts encore a venir sur ce compte, d'apres ce que le plateau a
    programme aujourd'hui (toutes series confondues). Aucun appel."""
    auj = time.strftime("%Y-%m-%d")
    heures = []
    for cle, e in auto_etats().items():
        if cle.endswith("|" + chan) and e.get("jour") == auj:
            heures += e.get("programmes") or []
    return len(a_venir(heures))


def file_en_attente(key, chan):
    e = _FILE_CACHE.get(chan)
    if e and time.time() - e[0] < FILE_CACHE_S:
        return e[1]
    try:
        n = publisher.buffer_etat_file(key, chan)[0]
    except publisher.PublishError:
        return e[1] if e else None
    _FILE_CACHE[chan] = (time.time(), n)
    return n


def brief_lu(c):
    """Le brief d'une campagne, relu depuis la base.

    Le `brut` ne sort PAS: il ne sert qu'a retrier sans redemander la
    page a Notion, et il double le poids de la reponse pour rien."""
    try:
        d = json.loads(c.get("brief_json") or "")
    except (TypeError, ValueError):
        d = None
    if not isinstance(d, dict):
        return {"vide": True, "url": c.get("brief_url") or "",
                "jeton": bool(brief.jeton())}
    d = dict(d)
    d.pop("brut", None)
    d["vide"] = False
    d["jeton"] = bool(brief.jeton())
    return d


def boucle_auto():
    time.sleep(20)                 # laisser le serveur finir de demarrer
    dernier_leger = 0.0
    # L'heure du dernier entretien est GARDEE SUR DISQUE : remise a zero a
    # chaque demarrage, elle le relancait a chaque ouverture du plateau —
    # deux a trois appels a Buffer par compte, chaque fois.
    try:
        dernier_menage = float(json.loads(ENTRETIEN_FICHIER.read_text("utf-8")).get("t") or 0)
    except (OSError, ValueError, TypeError):
        dernier_menage = 0.0
    while True:
        # D'ABORD ce dont l'heure est venue (publication directe) : monter
        # les videos de la suite peut prendre dix minutes.
        try:
            tour_directs()
        except Exception:                                   # noqa: BLE001
            pass
        for d in sorted(SERIES_DIR.glob("*/serie.json")):
            try:
                c = load_serie(d.parent.name)
                # `auto_demain` COMPTE AUSSI DANS LE FILTRE. En ne
                # regardant que `auto_jour`, une serie a zero aujourd'hui
                # mais reglee pour demain n'entrait jamais dans le tour:
                # la promotion vit dans `auto_jour_effectif`, qui n'etait
                # donc jamais appele, et le chiffre en attente dormait
                # pour toujours. Entrer ne coute rien — `auto_tour_serie`
                # ressort avant le premier appel a Buffer si le nombre du
                # jour est nul.
                if c and (int(c.get("auto_jour") or 0) > 0
                          or isinstance(c.get("auto_demain"), dict)):
                    auto_tour_serie(d.parent.name)
            except Exception:                               # noqa: BLE001
                pass
        # DEUX RYTHMES, parce que les taches ne coutent pas la meme chose.
        #
        # `tour_classement` et `tour_reddit` ne touchent pas a Buffer et
        # ne font, 99 fois sur 100, que comparer une date — ils restent
        # horaires, ce qui laisse `tour_reddit` scruter toutes les trois
        # heures comme il est regle. Ils vivent dans la boucle existante
        # plutot que dans un second fil: la regle « une seule tache de
        # fond » tient.
        #
        # `rattraper_echecs` (2 appels Buffer par compte) et `menage_r2`
        # (1 appel) passent eux a six heures: a l'heure ils coutaient 72
        # appels par jour sur un budget de 100 (3000 par 30 jours). Un
        # post rate repart donc au pire six heures plus tard, ce qui
        # reste bien avant la fin de la journee.
        if time.time() - dernier_leger > 3600:
            dernier_leger = time.time()
            for tache in (tour_classement, tour_reddit, tour_instagram):
                try:
                    tache()
                except Exception:                           # noqa: BLE001
                    pass
        # Une fois par JOUR (23/11), plus toutes les six heures : deux
        # appels par compte au lieu de douze. Un post refuse par Instagram
        # repart donc le lendemain, et une video reste un jour de plus sur
        # R2 (500 Mo au pire a vingt videos par jour, sur 10 Go).
        if time.time() - dernier_menage > ENTRETIEN_S:
            dernier_menage = time.time()
            try:
                ENTRETIEN_FICHIER.write_text(json.dumps({"t": dernier_menage}), "utf-8")
            except OSError:
                pass
            for tache in (rattraper_echecs, menage_r2):
                try:
                    tache()
                except Exception:                           # noqa: BLE001
                    pass
        try:
            tour_directs()                 # et encore apres les montages
        except Exception:                                   # noqa: BLE001
            pass
        time.sleep(AUTO_TOUR_S)


def mark_published(name, record):
    d = load_published()
    d[name] = record
    save_published(d)
    return record


def find_output(cid, name):
    """Chemin reel d'une video generee, en refusant toute sortie du dossier."""
    name = safe_filename(name)
    base = serie_path(cid)
    if not base:
        return None
    od = Path(remixer.output_dir(base, load_serie(cid)))
    target = od / name
    return target if within(od, target) and target.is_file() else None


def images_dir(serie_nom, mot, creer=False):
    """Dossier de la banque d'images d'un declencheur.

    `clips/_IMAGES/<Serie>/<mot>/`: nomme d'apres ce qu'on dit, pour qu'on
    sache ou deposer sans ouvrir l'app."""
    nom = folder_name(str(mot or "").strip()[:40] or "mot")
    d = IMAGES_DIR / folder_name(serie_nom or "serie") / nom
    if creer:
        d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------
# L'EDITEUR : le rail, l'apercu, les images de fond
# ------------------------------------------------------------------
# L'editeur ne cree AUCUNE donnee a lui: il lit les categories de la
# serie et ecrit ses blocs de texte dans `serie["editor"]`. Eteint, la
# serie se comporte exactement comme avant — c'est la condition pour
# qu'on puisse le tester sans risquer le mode qui tourne en production.

EDITEUR_SOUS_DOSSIER = "editeur"


def editeur_dir(cid, creer=False):
    d = SERIES_DIR / cid / EDITEUR_SOUS_DOSSIER
    if creer:
        d.mkdir(parents=True, exist_ok=True)
    return d


def piece_tiree(slot, src, t):
    """Une tuile de la frise: ce clip, a partir de `t`, avec sa vraie duree.

    MEME regle que `pick_trim`: la partie utile du clip (`par_clip`,
    debut/fin), sa vitesse fixee s'il en a une, et la duree de la
    categorie — sauf « garder au complet », ou le clip passe en entier.
    Un clip plus court que la duree demandee passe EN ENTIER: le tirage ne
    doit pas l'etirer sur la frise. `seek` est l'endroit du fichier ou
    l'apercu commence; `src_dur`, la longueur du FICHIER, pour ne pas
    laisser tirer une tuile au-dela de sa fin."""
    a, b, longueur = remixer.plage_utile(str(src), slot)
    vit = float(remixer.clip_regl(slot, src).get("vitesse") or 1.0)
    utile = max(0.1, (b - a) / vit)
    lo = float(slot.get("dur_min") or 0)
    hi = float(slot.get("dur_max") or 0)
    d = min(random.uniform(lo or hi, hi), utile) \
        if hi > 0 and not slot.get("complet") else utile
    # Silences coupes : la parole decide, comme dans `process_clip`. Sur la
    # frise, du premier au dernier mot (l'apercu joue d'un trait : les
    # pauses du milieu, en mode « tous », ne sautent qu'a l'export). Jamais
    # de transcription lancee ici : seulement si elle est deja en cache.
    if slot.get("silences") in remixer.SILENCES and transcription.en_cache(str(src)):
        co = remixer.coupes_parole(str(src), slot)
        if co:
            a = co[0][0]
            d = max(0.1, (co[-1][1] - a if slot["silences"] == "bords"
                          else sum(y - x for x, y in co)) / vit)
    return {"id": slot["id"], "name": slot.get("name") or "",
            "clip": os.path.basename(str(src)),
            "debut": round(t, 3), "fin": round(t + d, 3),
            "duree": round(d, 3), "vide": False,
            "seek": round(a, 3), "vitesse": vit,
            "src_dur": round(longueur, 3)}


def editeur_tirage(cid, c=None):
    """UN tirage possible de la serie: la sequence avec ses vraies durees.

    Le rail ne montre pas « la » video, il en montre UNE. Une serie est
    une recette: les clips s'echangent a chaque generation et la longueur
    bouge avec eux. C'est pour ca qu'un bloc de texte s'accroche a une
    CATEGORIE et pas a une seconde — voir `remixer.editor_fenetre`.

    La duree suit la meme regle que `pick_trim`: la plage de la categorie
    si elle en fixe une, sinon le clip en entier."""
    c = c or load_serie(cid)
    if not c:
        return None
    sd = SERIES_DIR / cid
    s = dict(remixer.DEFAULT_SETTINGS)
    s.update(c.get("settings") or {})
    # Une serie SPLIT n'a pas une piste mais trois, et deux phases. Elle a
    # sa propre lecture — meme fonctions que `generate`, meme geometrie.
    if s.get("split") and not s.get("raw"):
        return editeur_tirage_split(cid, c, s, sd)
    # MEME REGLE QUE `pick_sequence`: on saute les categories mises de
    # cote, celles qui s'INCRUSTENT par-dessus la video (elles ne sont pas
    # un plan) et celles d'un split; une categorie peut fournir plusieurs
    # clips (min/max), qui se suivent. Un tirage qui ne suit pas la meme
    # regle que le montage montrerait une video qui n'existera jamais.
    rail, t = [], 0.0
    for slot in c.get("slots", []):
        if slot.get("off") or slot.get("incrust") or slot.get("split_role"):
            continue
        pool = remixer.slot_clips(sd, slot)
        if not pool:
            continue                  # le bac a medias la montre, vide
        lo_n, hi_n = int(slot.get("min", 1)), int(slot.get("max", 1))
        n = random.randint(lo_n, max(lo_n, hi_n))
        for src in random.sample(pool, min(n, len(pool))):
            p = piece_tiree(slot, src, t)
            rail.append(p)
            t = p["fin"]
    return {"rail": rail, "total": round(t, 3),
            "w": int((c.get("settings") or {}).get("width") or 1080),
            "h": int((c.get("settings") or {}).get("height") or 1920)}


def editeur_tirage_split(cid, c, s, sd):
    """Le tirage d'une serie SPLIT. Deux phases, trois pistes.

    On refait ici ce que fait `generate`, avec les memes fonctions —
    `split_slots`, `split_fenetres`, `etapes_tirees` — et surtout la MEME
    geometrie (`split_geom`). Recopier les 216/615/67/818/204 dans
    l'interface, c'est se garantir qu'un jour l'apercu montrera un
    montage que ffmpeg ne fabrique pas."""
    plans, slots_h, slot_b, etapes = remixer.split_slots(c)
    if not slots_h or not slot_b:
        manque = "du haut" if not slots_h else "du bas"
        return {"erreur": f"Aucune catégorie n'est marquée « moitié {manque} »."}

    bags = {}
    textes = [x for x in (c.get("captions") or []) if x.strip()]

    # Phase 1: les plans pleins cadre.
    piste_plans, t = [], 0.0
    for sl in plans:
        pool = remixer.slot_clips(sd, sl)
        if not pool:
            continue
        lo_n, hi_n = int(sl.get("min", 1)), int(sl.get("max", 1))
        for src in random.sample(pool, min(random.randint(lo_n, max(lo_n, hi_n)), len(pool))):
            p = piece_tiree(sl, src, t)
            piste_plans.append(p)
            t = p["fin"]
    t0 = round(t, 3)                       # ou commence le split

    # Phase 2: le split.
    # Plusieurs clips qui s'enchainent en bas : le clip du bas est FABRIQUE
    # a l'export (remixer.bas_enchaine). L'apercu ne sait pas le jouer — on
    # le dit plutot que de montrer le premier seul.
    if len(remixer.bas_slots(c)) > 1:
        return {"erreur": "Plusieurs clips s'enchaînent en bas : pas d'aperçu, exporte une vidéo pour voir."}
    pools_h = [remixer.slot_clips(sd, sl) for sl in slots_h]
    pool_b = remixer.slot_clips(sd, slot_b)
    if not pool_b or any(not x for x in pools_h):
        vide = slot_b["name"] if not pool_b else slots_h[pools_h.index([])]["name"]
        return {"erreur": f"Aucun clip dans « {vide} »."}
    tires_h = [(sl, random.choice(pool)) for sl, pool in zip(slots_h, pools_h)]
    src_b = random.choice(pool_b)
    # Le bas dans sa partie GARDEE (outil de coupe) : memes chiffres que
    # l'export, et l'apercu entre dans le fichier au meme endroit.
    slot_b, entree_b, duree_b = remixer.bas_vu(slot_b, src_b)
    duree_b = duree_b or 0.0
    try:
        rails, tete, _ancre = remixer.split_fenetres(tires_h, src_b, slot_b, duree_b)
    except Exception as e:                                  # noqa: BLE001
        return {"erreur": str(e)}
    duree_split = round(max(0.0, duree_b - (tete or 0.0)), 3)

    # UN RAIL DU HAUT PEUT S'ARRETER AVANT SA FENETRE: son clip est plus
    # court que le bas, et la moitie haute passe alors au NOIR jusqu'a la
    # coupe suivante (`eof_action=pass`, jamais une image figee). `image`
    # est l'instant ou il n'y a plus rien a montrer. Sans lui, la frise
    # dessinait la tuile jusqu'au bout et l'apercu cherchait une image au
    # dela de la fin du fichier — la ou la vraie video est noire.
    piste_haut = []
    for (sl, src, deb, fin, seek) in rails:
        dur = remixer.probe(str(src))[0] or 0.0
        image = min(fin, deb + max(0.0, dur - (seek or 0.0)))
        piste_haut.append({"id": sl["id"], "name": sl.get("name") or "",
                           "clip": os.path.basename(str(src)),
                           "seek": round(seek, 3),
                           "debut": round(t0 + deb, 3), "fin": round(t0 + fin, 3),
                           "image": round(t0 + image, 3)})
    piste_bas = {"id": slot_b["id"], "name": slot_b.get("name") or "",
                 "clip": os.path.basename(str(src_b)), "seek": round(entree_b + (tete or 0.0), 3),
                 "debut": t0, "fin": round(t0 + duree_split, 3)}

    # La bande commence a la PREMIERE COUPE, pas a zero: avant, le bas
    # montre encore l'accroche et une etape posee dessus decrirait un
    # ecran qui n'est pas la.
    t_et = rails[1][2] if len(rails) > 1 else 0.0
    piste_et, te = [], t0 + t_et
    # Pendant l'accroche, la bande tient le texte du PREMIER RAIL du haut
    # (voir process_split). Sans lui, l'apercu montrait une bande vide la
    # ou la video affiche deja une phrase.
    if t_et > 0.0:
        pool = remixer.slot_captions(rails[0][0], textes)
        if pool:
            piste_et.append({"id": "accroche|" + rails[0][0]["id"],
                             "name": rails[0][0].get("name") or "",
                             "texte": random.choice(pool), "accroche": True,
                             "debut": t0, "fin": round(t0 + t_et, 3)})
    tires_et = remixer.etapes_tirees(etapes, s, textes, True, bags)
    for k, (sl, texte, d) in enumerate(tires_et):
        fin = (t0 + duree_split) if k == len(tires_et) - 1 else min(te + d, t0 + duree_split)
        if te >= t0 + duree_split:
            break                          # commence apres la fin: ne s'affiche pas
        piste_et.append({"id": sl["id"], "name": sl.get("name") or "",
                         "texte": texte or "", "debut": round(te, 3),
                         "fin": round(fin, 3)})
        te += d

    total = round(t0 + duree_split, 3)
    return {"split": True, "total": total, "split_debut": t0,
            "geo": remixer.split_geom(s), "h": int(s["height"]), "w": int(s["width"]),
            "plans": piste_plans, "hauts": piste_haut, "bas": piste_bas,
            "etapes": piste_et,
            "manque_etapes": max(0, len(tires_et)
                                 - sum(1 for e in piste_et if not e.get("accroche")))}


def editeur_clip(cid, slot_id, clip):
    """Le fichier d'un clip tire, pour la lecture dans l'editeur."""
    c = load_serie(cid)
    if not c:
        return None
    slot = next((x for x in c.get("slots", []) if x.get("id") == slot_id), None)
    if not slot:
        return None
    return next((x for x in remixer.slot_clips(SERIES_DIR / cid, slot)
                 if os.path.basename(str(x)) == clip), None)


# LES AIDES DE PREMIERE FOIS (25/11, « premiere fois que t'arrives tu mets
# genre un tuto ou un micro texte / bullet point de c'est quoi, comment ca
# marche »). L'ecran de bienvenue et une petite carte en tete de chaque
# ecran, vus UNE fois. Ce qui a ete vu est garde ICI et pas dans le
# navigateur : Safari et Chrome n'ont pas le meme stockage, et on reverrait
# tout en changeant de navigateur.
AIDES_FICHIER = ROOT / "aides.json"


def aides_vues():
    try:
        d = json.loads(AIDES_FICHIER.read_text("utf-8"))
        return [str(x) for x in d.get("vues") or []][:60]
    except (OSError, ValueError, AttributeError):
        return []


def aides_noter(cles):
    vues = aides_vues()
    for c in cles:
        c = str(c)[:40]
        if c and c not in vues:
            vues.append(c)
    try:
        AIDES_FICHIER.write_text(json.dumps({"vues": vues}), "utf-8")
    except OSError:
        pass
    return vues


# L'OUTIL DE COUPE (25/11, « un bouton sur les clips pour cut les debut et
# fin, mais faut que ca soit precis et fluide au niveau du preview »).
# Chercher une image dans un .mov de telephone est lent : le navigateur doit
# redecoder depuis la derniere image cle, parfois deux secondes plus tot, et
# l'image saute au lieu de suivre la poignee. On fabrique donc une COPIE DE
# TRAVAIL du clip — 480 de haut, 30 images/s, une image cle toutes les trois
# — ou n'importe quel instant s'affiche tout de suite. Elle garde la ligne
# de temps de la source (rien n'est coupe en tete), donc une seconde lue
# dessus est une seconde du fichier. Mesure : 1,0 s pour un clip de 10 s en
# 1080p60, 1,7 Mo. Avec elle : la PELLICULE (une seule image, les vignettes
# cote a cote) et l'ONDE du son — un cri se voit avant de s'entendre.
APERCUS_DIR = ROOT / ".apercus"
APERCU_JOURS = 7            # une copie pas rouverte depuis est effacee
APERCU_IPS = 30
_apercu_verrous = {}
_apercu_garde = threading.Lock()


def clip_source(c, cid, slot_id, clip):
    """(categorie, chemin) d'un clip par son nom, ou (None, None)."""
    slot = next((x for x in (c or {}).get("slots", []) if x.get("id") == slot_id), None)
    if not slot:
        return None, None
    src = next((x for x in remixer.slot_clips_all(SERIES_DIR / cid, slot)
                if os.path.basename(str(x)) == clip), None)
    return slot, src


def clip_coupable(c, slot):
    """Le debut et la fin de ses clips se choisissent-ils ? TOUS, depuis le
    25/11 (« ajoute la possibilite de couper TOUT les clips ») : le bas d'un
    split (`remixer.bas_vu`), la prise d'une serie « on the spot »
    (`coupes_parole` part de la partie gardee), le clip incruste. Seule une
    etape n'a pas de clip."""
    return slot.get("split_role") != "etape"


def clip_repere_cle(c, slot):
    """LE RENDEZ-VOUS D'UN SPLIT SE POSE AUSSI A LA MAIN (25/11) : `depart`
    sur les clips de la premiere categorie « haut » (la reaction), `ancre`
    sur ceux de la premiere « bas » (le moment fort) — les deux instants que
    `split_fenetres` fait tomber ensemble, et que Claude situe a 0,2-0,5 s
    pres quand rien ne se mesure. Rend la cle, ou None."""
    if not (c.get("settings") or {}).get("split") or c.get("prise"):
        return None
    _plans, hauts, _b, _e = remixer.split_slots(c)
    bas = remixer.bas_slots(c)
    if hauts and hauts[0].get("id") == slot.get("id"):
        return "depart"
    if bas and bas[0].get("id") == slot.get("id"):
        return "ancre"
    return None


def apercu_menage():
    limite = time.time() - APERCU_JOURS * 86400
    try:
        for f in APERCUS_DIR.iterdir():
            if f.is_file() and f.stat().st_mtime < limite:
                f.unlink()
    except OSError:
        pass


def clip_apercu(cid, slot_id, clip):
    """La copie de travail d'un clip, sa pellicule et son onde. Fabriquees
    une fois (cle chemin|mtime|taille), gardees `APERCU_JOURS` jours.
    -> dict pour l'outil de coupe, ou None."""
    c = load_serie(cid)
    slot, src = clip_source(c, cid, slot_id, clip)
    if not src:
        return None
    try:
        st = os.stat(src)
    except OSError:
        return None
    cle = hashlib.sha1(f"{src}|{st.st_mtime}|{st.st_size}".encode("utf-8")).hexdigest()[:16]
    APERCUS_DIR.mkdir(parents=True, exist_ok=True)
    mp4, jpg, fiche = (APERCUS_DIR / f"{cle}.{e}" for e in ("mp4", "jpg", "json"))
    duree = remixer.probe(str(src))[0] or 0.0
    with _apercu_garde:
        verrou = _apercu_verrous.setdefault(cle, threading.Lock())
    # Deux clics de suite sur le meme clip : le second attend le premier au
    # lieu de lancer un deuxieme ffmpeg sur le meme fichier.
    with verrou:
        info = None
        if mp4.exists() and fiche.exists():
            try:
                info = json.loads(fiche.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = None
        if info is None:
            apercu_menage()
            tmp = APERCUS_DIR / f"{cle}.tmp.mp4"
            try:
                # `-g 3 -bf 0` : au pire deux images a decoder pour en
                # montrer une. Ecrit a cote puis renomme : un fichier a
                # moitie fait ne doit jamais etre servi.
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(src),
                     "-vf", f"fps={APERCU_IPS},scale=-2:480",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                     "-g", "3", "-bf", "0", "-pix_fmt", "yuv420p",
                     "-c:a", "aac", "-b:a", "64k", "-ac", "1",
                     "-movflags", "+faststart", str(tmp)],
                    check=True, timeout=600, capture_output=True)
                os.replace(tmp, mp4)
            except (subprocess.SubprocessError, OSError):
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return None
            larg, haut = 270, 480
            try:
                r = subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "stream=width,height", "-of", "csv=p=0", str(mp4)],
                    capture_output=True, text=True, timeout=30)
                larg, haut = (int(x) for x in r.stdout.strip().split(",")[:2])
            except (subprocess.SubprocessError, OSError, ValueError):
                pass
            # 24 vignettes cote a cote, toujours : c'est la page qui choisit
            # lesquelles montrer selon la largeur de sa bande et la forme du
            # clip (vertical ou horizontal).
            n = 24
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(mp4),
                     "-vf", f"fps={n / max(0.2, duree):.5f},scale=-2:96,tile={n}x1",
                     "-frames:v", "1", "-q:v", "5", str(jpg)],
                    check=True, timeout=120, capture_output=True)
            except (subprocess.SubprocessError, OSError):
                pass
            info = {"n": n, "larg": larg, "haut": haut,
                    "pics": voix_pics(mp4, 240) if remixer.probe(str(src))[1] else []}
            try:
                fiche.write_text(json.dumps(info), encoding="utf-8")
            except OSError:
                pass
        else:
            # Rouverte : elle repart pour `APERCU_JOURS` jours.
            for f in (mp4, jpg, fiche):
                try:
                    os.utime(f)
                except OSError:
                    pass
    regl = remixer.clip_regl(slot, src)
    rcle = clip_repere_cle(c, slot)
    rep = remixer.repere(slot, src, rcle) if rcle else None
    return {"video": f"/media/apercu/{cle}.mp4",
            "bande": f"/media/apercu/{cle}.jpg" if jpg.exists() else "",
            "n": info.get("n") or 0, "pics": info.get("pics") or [],
            "larg": info.get("larg") or 270, "haut": info.get("haut") or 480,
            "duree": round(duree, 3), "ips": APERCU_IPS,
            "debut": round(_nombre(regl.get("debut")), 2),
            "fin": round(_nombre(regl.get("fin")), 2),
            "coupable": clip_coupable(c, slot),
            "repere": {"cle": rcle, "t": None if not isinstance(rep, float) else round(rep, 2)}
                      if rcle else None}


COUPE_MINI = 0.3            # on ne garde jamais moins que ca d'un clip


def clip_coupe(cid, slot_id, clip, debut, fin, rep=...):
    """Pose la partie utile d'un clip, choisie A LA MAIN (`par_clip[nom]` :
    `debut`, `fin`, et `main` qui le dit). Au centieme, sans les seuils du
    detecteur : la personne a regarde image par image. Le clip est note
    comme deja regarde (`moments_vus`) — le monteur ne repasse pas derriere.
    `debut` et `fin` a 0 = le clip entier. `rep` = l'instant du rendez-vous
    de ce clip (voir `clip_repere_cle`), None pour le retirer, absent pour
    ne pas y toucher. Leve ValueError."""
    c = load_serie(cid)
    slot, src = clip_source(c, cid, slot_id, clip)
    if not src:
        raise ValueError("Clip introuvable")
    d = remixer.probe(str(src))[0] or 0.0
    rcle = clip_repere_cle(c, slot)
    if rep is not ... and rcle:
        sy = slot.setdefault("sync", {})
        r = dict(sy.get(clip) or {}) if isinstance(sy.get(clip), dict) else {}
        if rep is None:
            r.pop(rcle, None)
        else:
            r[rcle] = round(min(_nombre(rep), d), 2)
        if r:
            sy[clip] = r
        else:
            sy.pop(clip, None)
        if not sy:
            slot.pop("sync", None)
    if not clip_coupable(c, slot):
        save_serie(c)
        return serie_detail(cid)
    a = min(_nombre(debut), d)
    b = _nombre(fin)
    b = d if not b else min(b, d)
    if b - a < COUPE_MINI:
        raise ValueError("Il faut garder au moins 0,3 s du clip")
    pc = slot.setdefault("par_clip", {})
    regl = dict(pc.get(clip) or {}) if isinstance(pc.get(clip), dict) else {}
    for cle, garde, v in (("debut", a >= 0.02, a), ("fin", d - b >= 0.02, b)):
        if garde:
            regl[cle] = round(v, 2)
        else:
            regl.pop(cle, None)
    if regl.get("debut") or regl.get("fin"):
        regl["main"] = 1
    else:
        regl.pop("main", None)
    if regl:
        pc[clip] = regl
    else:
        pc.pop(clip, None)
    if not pc:
        slot.pop("par_clip", None)
    # Le changement de detecteur se regle ICI aussi (voir `ia_moments`) :
    # sinon, dans une serie jamais regardee, ce clip serait le premier de
    # `moments_vus`, donc pris pour un clip « vu par l'ancien detecteur » et
    # redecoupe par Claude a la generation suivante — la coupe a la main
    # effacee (vu a l'essai, 25/11).
    if int(c.get("moments_v") or 1) < ia.MOMENTS_VERSION:
        c["moments_revoir"] = sorted(set(c.get("moments_vus") or []))
        c["moments_v"] = ia.MOMENTS_VERSION
    c["moments_vus"] = sorted(set(c.get("moments_vus") or []) | {clip})[-400:]
    for cle in ("moments_revoir", "moments_notes"):
        v = c.get(cle)
        if isinstance(v, list) and clip in v:
            v.remove(clip)
        elif isinstance(v, dict):
            v.pop(clip, None)
        if cle in c and not c[cle]:
            c.pop(cle)
    save_serie(c)
    return serie_detail(cid)


def voix_dir(cid):
    return SERIES_DIR / cid / remixer.VOIX_SOUS_DOSSIER


def voix_pics(path, n=160):
    """L'allure de l'onde, en `n` barres de 0 a 100, pour la piste de son.
    Decodee a 2 kHz: on dessine une silhouette, pas un spectre."""
    import audioop
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                        "-ar", "2000", "-f", "s16le", "-"], capture_output=True)
    d = r.stdout
    if not d:
        return []
    pas = max(2, (len(d) // n) // 2 * 2)
    pics = [audioop.max(d[i:i + pas], 2) for i in range(0, len(d) - 1, pas)][:n]
    m = max(pics) or 1
    # Racine: une voix a beaucoup de passages moyens et peu de pics, sans
    # elle l'onde se lisait comme une ligne plate avec trois epines.
    return [int(round((x / m) ** 0.5 * 100)) for x in pics]


def editeur_captions(cid, d):
    """Les captions du tirage AFFICHE dans l'editeur.

    Memes fonctions que l'export (`editor_mots`, `editor_captions_morceaux`)
    mais sur les pieces que l'editeur montre — le clip pris depuis le
    debut (ou son `seek` dans un split), comme l'apercu image par image.
    Les PNG sont dessines ici, par la meme fonction que l'export."""
    import captions
    import transcription
    c = load_serie(cid)
    if not c:
        return None
    s = dict(remixer.DEFAULT_SETTINGS)
    s.update(c.get("settings") or {})
    sd = SERIES_DIR / cid
    slots = {x["id"]: x for x in c.get("slots", [])}
    split = bool(s.get("split") and not s.get("raw"))

    def source(p):
        sl = slots.get(str(p.get("slot") or ""))
        if not sl:
            return None, None
        f = next((x for x in remixer.slot_clips(sd, sl)
                  if os.path.basename(str(x)) == str(p.get("clip") or "")), None)
        return sl, f

    pieces = []
    for p in (d.get("pieces") or [])[:200]:
        sl, f = source(p)
        if not f:
            continue
        try:
            deb, fin = float(p.get("debut") or 0), float(p.get("fin") or 0)
            seek = float(p.get("seek") or 0)
        except (TypeError, ValueError):
            continue
        regl = remixer.clip_regl(sl, f)
        son = bool(sl.get("son") or s.get("parle"))
        if regl.get("son") is not None:
            son = bool(regl["son"])
        if regl.get("volume") is not None and float(regl["volume"]) <= 0.001:
            son = False
        son = son and bool(remixer.probe(str(f))[1])
        vit = float(regl.get("vitesse") or 1.0)
        pieces.append((str(p.get("role") or ""), deb, fin, seek, f, son, vit))

    # Le split ne garde qu'UNE voix, comme `process_split`: le PREMIER
    # rail du haut s'il garde le son (coupee a son `seek` et a sa fin),
    # sinon le bas.
    hauts = sorted((x for x in pieces if x[0] == "haut"), key=lambda x: x[1])
    voix_haut = bool(hauts and hauts[0][5] and hauts[0][1] <= 0.0)
    pistes = []
    for role, deb, fin, seek, f, son, vit in pieces:
        if role == "haut":
            vx = (str(f), seek, fin - deb, 1.0) if (voix_haut and hauts[0][1] == deb) else None
        elif role == "bas":
            vx = (str(f), seek or None, (fin - deb) if seek else None, 1.0) \
                if (son and not voix_haut) else None
        else:
            # La piece commence a `seek` dans le fichier (le debut utile du
            # clip) et en consomme `duree * vitesse`.
            vx = (str(f), seek or None, (fin - deb) * vit, vit) if son else None
        pistes.append((deb, fin - deb, vx))

    sons = []
    for a in (d.get("sons") or [])[:60]:
        f = voix_dir(cid) / safe_filename(str(a.get("fichier") or ""))
        if f.is_file():
            try:
                sons.append((str(f), max(0.0, float(a.get("debut") or 0)), 1.0,
                             max(0.0, float(a.get("entree") or 0)),
                             float(a.get("sortie") or 0) or None))
            except (TypeError, ValueError):
                pass
    if not transcription.disponible():
        return {"morceaux": [], "manque": "whisper-cli introuvable"}
    mots = remixer.editor_mots(c, s, pistes, sons)
    morceaux = remixer.editor_captions_morceaux(c, mots)
    dossier = editeur_dir(cid, creer=True)
    rendus = remixer.editor_captions_rendu(c, s, morceaux, float("inf"), str(dossier))
    out = []
    for (texte, a, b, k), (png, _a, _b, y, *_x) in zip(morceaux, rendus):
        out.append({"texte": texte, "debut": a, "fin": b, "cle": k,
                    "png": f"/media/editeur/{cid}/{os.path.basename(png)}",
                    "y": round(y / float(s["height"]), 4)})
    return {"morceaux": out, "n_mots": len(mots)}


# Les styles qu'un bloc de l'editeur peut choisir: ceux de `captions.STYLES`
# qui se lisent sur une video (blanc et noir sans contour disparaissent sur
# un fond de meme couleur).
BLOC_STYLES = ("contour", "pastille", "nu")


def editeur_apercu(cid, bloc, c=None):
    """Dessine un bloc tel qu'il sortira. -> (nom du png, hauteur) ou None.

    MEME fonction que le montage (`captions.render`, via le cache) et
    memes reglages. Un apercu qui redessinerait le texte a sa facon
    mentirait le jour ou les deux divergeraient — c'est la regle de
    l'apercu des templates, elle vaut ici aussi."""
    import captions
    c = c or load_serie(cid)
    if not c:
        return None
    txt = (bloc.get("texte") or "").strip()
    if not txt:
        return None
    s = dict(remixer.DEFAULT_SETTINGS)
    s.update(c.get("settings") or {})
    d = editeur_dir(cid, creer=True)
    out = d / ("b_" + hashlib.sha1(
        f"{txt}|{bloc.get('caption_size')}|{bloc.get('caption_larg')}"
        f"|{bloc.get('caption_lead')}|{bloc.get('style')}".encode("utf-8")).hexdigest()[:12] + ".png")
    r = captions.render(
        txt, s["width"], s["height"], str(out),
        size=int(bloc.get("caption_size") or s.get("caption_size", 56)),
        style=(bloc.get("style") if bloc.get("style") in BLOC_STYLES
               else s.get("caption_style", "contour")),
        font_ps=captions.FONT_CHOICES.get(s.get("caption_font", "")),
        outline=s.get("caption_outline"),
        lead=int(bloc.get("caption_lead") or 0) or None,
        larg=float(bloc.get("caption_larg") or s.get("caption_larg") or 0) or None)
    return (out.name, r[1]) if r else None


def editeur_cadre(cid, slot_id, clip, t=0.0):
    """Une image du clip tire, pour servir de fond a l'apercu."""
    c = load_serie(cid)
    if not c:
        return None
    slot = next((x for x in c.get("slots", []) if x.get("id") == slot_id), None)
    if not slot:
        return None
    src = next((x for x in remixer.slot_clips(SERIES_DIR / cid, slot)
                if os.path.basename(str(x)) == clip), None)
    if not src:
        return None
    d = editeur_dir(cid, creer=True)
    out = d / ("c_" + hashlib.sha1(
        f"{src}|{t:.2f}".encode("utf-8")).hexdigest()[:12] + ".jpg")
    if not out.exists():
        try:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}",
                            "-i", str(src), "-frames:v", "1", "-q:v", "4", str(out)],
                           check=True, timeout=30)
        except (subprocess.SubprocessError, OSError):
            return None
    return out if out.exists() else None


def badges_dir(serie_nom, creer=False):
    """Dossier des pastilles posees sur la reaction d'un split screen.

    `clips/_BADGES/<Serie>/` — un PNG a fond transparent par pastille, tire
    sans remise comme un clip. Il vit dans `clips/` et porte le NOM de la
    serie pour qu'on y depose un fichier depuis le Finder sans ouvrir
    l'app, comme la banque d'images et le pot de musiques. Relu a chaque
    appel, jamais mis en cache."""
    return BADGES_DIR / folder_name(serie_nom or "serie")


def musique_dir(camp, creer=False):
    """Dossier des musiques d'une campagne, ou None si elle n'existe pas.

    Nomme d'apres la CAMPAGNE et non son numero: le dossier est fait pour
    etre ouvert dans le Finder, `_MUSIQUES/17/` n'aurait rien dit. Le
    renommage d'une campagne renomme le dossier (voir `renommer_musiques`),
    donc rien n'est stocke: on le recalcule a chaque fois.

    `camp` accepte un id (ce que donne une URL) ou la ligne complete, pour
    eviter une lecture de base quand on l'a deja."""
    if not isinstance(camp, dict):
        cid = str(camp or "").strip()
        if not cid.isdigit():
            return None
        camp = plateau.campaign(int(cid))
        if not camp:
            return None
    d = MUSIQUES_DIR / folder_name(camp.get("name") or f"campagne-{camp['id']}")
    if creer:
        d.mkdir(parents=True, exist_ok=True)
    return d


def migrer_musiques():
    """Deplace l'ancien `musiques/<id>/` vers `clips/_MUSIQUES/<Nom>/`.

    Premiere version du pot commun: un dossier a la racine, nomme d'apres
    le numero de la campagne. Illisible dans le Finder, et pas la ou les
    fichiers se deposent. Idempotent: une fois vide, l'ancien dossier
    disparait et la fonction n'a plus rien a faire."""
    vieux = ROOT / "musiques"
    if not vieux.is_dir():
        return
    for d in list(vieux.iterdir()):
        if not d.is_dir() or not d.name.isdigit():
            continue
        cible = musique_dir(d.name, creer=True)
        if cible:
            for f in d.iterdir():
                if f.is_file() and not (cible / f.name).exists():
                    try:
                        os.replace(str(f), str(cible / f.name))
                    except OSError:
                        pass
        _rmdir_vide(d)
    _rmdir_vide(vieux)


def _rmdir_vide(d):
    """Supprime un dossier vide, en tolerant le `.DS_Store` du Finder.

    Sans ca l'ancien dossier survivait indefiniment a la migration: macOS y
    depose un `.DS_Store` des qu'on l'ouvre une fois, et `rmdir` refuse.
    On se retrouvait avec deux dossiers de musiques, dont un mort."""
    try:
        restes = list(d.iterdir())
        if all(f.name in (".DS_Store", ".localized") for f in restes):
            for f in restes:
                f.unlink()
            d.rmdir()
    except OSError:
        pass


def renommer_musiques(camp, nouveau_nom):
    """Suit le renommage d'une campagne, sinon ses musiques disparaissent.

    Le dossier porte le nom: le changer sans deplacer le dossier laisserait
    les fichiers derriere, et la campagne se retrouverait sans musique du
    jour au lendemain sans qu'aucun message ne l'explique."""
    ancien = musique_dir(camp)
    nouveau = MUSIQUES_DIR / folder_name(nouveau_nom or f"campagne-{camp['id']}")
    if not ancien or ancien == nouveau or not ancien.is_dir():
        return
    try:
        if nouveau.exists():
            # Deja pris (deux campagnes de meme nom): on verse dedans
            # plutot que d'ecraser quoi que ce soit.
            for f in ancien.iterdir():
                cible = nouveau / f.name
                if not cible.exists():
                    os.replace(str(f), str(cible))
            if not any(ancien.iterdir()):
                ancien.rmdir()
        else:
            os.replace(str(ancien), str(nouveau))
    except OSError:
        pass


def all_outputs_dir():
    d = OUTPUT_DIR / ALL_OUTPUTS_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def serie_output_dirs():
    """(id, nom, dossier_de_sortie) pour chaque serie."""
    res = []
    for meta in list_series():
        cc = load_serie(meta["id"])
        if not cc:
            continue
        od = Path(remixer.output_dir(SERIES_DIR / meta["id"], cc))
        res.append((meta["id"], meta["name"], od))
    return res


def sync_all_outputs():
    """Place un lien physique de chaque video dans un dossier unique.

    Un lien physique ne recopie pas les octets: le fichier apparait a deux
    endroits mais n'occupe l'espace qu'une fois. Supprimer le lien ne
    supprime pas l'original."""
    dest = all_outputs_dir()
    vus = set()
    for cid, nom, od in serie_output_dirs():
        if not od.exists():
            continue
        for f in sorted(od.glob("*.mp4")):
            cible = dest / f.name
            vus.add(cible.name)
            if cible.exists():
                continue
            try:
                os.link(str(f), str(cible))
            except OSError:
                try:
                    shutil.copy2(str(f), str(cible))
                except OSError:
                    pass
    for f in list(dest.glob("*.mp4")):
        if f.name not in vus:
            try:
                f.unlink()
            except OSError:
                pass
    return len(vus)


def all_outputs():
    items = []
    pub = load_published()
    for cid, nom, od in serie_output_dirs():
        if not od.exists():
            continue
        for f in od.glob("*.mp4"):
            try:
                st = f.stat()
            except OSError:
                continue
            items.append({"cid": cid, "serie": nom, "name": f.name,
                          "size": st.st_size, "mtime": st.st_mtime,
                          "published": pub.get(f.name)})
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {"dir": str(all_outputs_dir()), "count": len(items), "items": items}


def purge_outputs(cid=None):
    """Supprime les videos generees. Ne touche jamais aux clips sources."""
    n = 0
    for c_id, nom, od in serie_output_dirs():
        if cid and c_id != cid:
            continue
        if not od.exists():
            continue
        base = SERIES_DIR / c_id
        # Vider UNE serie dont le dossier est partage ne doit prendre que
        # ses propres videos — sinon « Tout supprimer » sur l'une vidait
        # aussi l'autre. Le grand menage (cid=None) prend tout, comme avant.
        if cid and series_sharing_output(c_id, od):
            fichiers = own_outputs(c_id, od)
        else:
            fichiers = list(od.glob("*.mp4"))
        for f in fichiers:
            try:
                f.unlink()
                n += 1
            except OSError:
                continue
            try:
                (base / "thumbs" / (f.name + ".jpg")).unlink()
            except OSError:
                pass
    # Les lignes du pipeline suivent les fichiers: « pretes a poster » doit
    # retomber a zero quand on vide. Le journal des generations, lui, n'est
    # jamais touche — le compteur des 24 h reste juste.
    try:
        if cid:
            plateau.forget_series(cid)
        else:
            plateau.forget_all_generated()
    except Exception:                                       # noqa: BLE001
        pass
    sync_all_outputs()
    return n


# ------------------------------------------------------------------
# File d'attente : plusieurs series generees l'une apres l'autre
# ------------------------------------------------------------------
def queue_snapshot():
    with QUEUE_LOCK:
        st = dict(QUEUE_STATE)
        st["items"] = [dict(i) for i in QUEUE]
    return st


def queue_add(entries):
    noms = {c["id"]: c["name"] for c in list_series()}
    ajoutes = 0
    with QUEUE_LOCK:
        for e in entries or []:
            cid = str((e or {}).get("cid") or "")
            try:
                count = int((e or {}).get("count") or 0)
            except (TypeError, ValueError):
                count = 0
            if cid not in noms or count <= 0:
                continue
            QUEUE.append({"qid": uuid.uuid4().hex[:8], "cid": cid,
                          "name": noms[cid], "count": min(count, 200),
                          "done": 0, "status": "en attente",
                          "message": "", "error": ""})
            ajoutes += 1
    queue_start()
    return ajoutes


def queue_start():
    with QUEUE_LOCK:
        if QUEUE_STATE["running"]:
            return
        if not any(i["status"] == "en attente" for i in QUEUE):
            return
        QUEUE_STATE["running"] = True
        QUEUE_STATE["stop"] = False
    threading.Thread(target=queue_worker, daemon=True).start()


def queue_stop():
    with QUEUE_LOCK:
        QUEUE_STATE["stop"] = True
        for i in QUEUE:
            if i["status"] == "en attente":
                i["status"] = "annule"


def queue_clear():
    with QUEUE_LOCK:
        QUEUE[:] = [i for i in QUEUE if i["status"] == "en cours"]


def queue_worker():
    while True:
        with QUEUE_LOCK:
            if QUEUE_STATE["stop"]:
                for i in QUEUE:
                    if i["status"] == "en attente":
                        i["status"] = "annule"
                QUEUE_STATE["running"] = False
                QUEUE_STATE["current"] = None
                return
            item = next((i for i in QUEUE if i["status"] == "en attente"), None)
            if not item:
                QUEUE_STATE["running"] = False
                QUEUE_STATE["current"] = None
                return
            item["status"] = "en cours"
            QUEUE_STATE["current"] = item["qid"]
            qid, cid, count = item["qid"], item["cid"], item["count"]

        c = load_serie(cid)
        if not c:
            with QUEUE_LOCK:
                item["status"] = "erreur"
                item["error"] = "Série introuvable"
            continue

        def progress(done, total, msg, _q=qid):
            with QUEUE_LOCK:
                for i in QUEUE:
                    if i["qid"] == _q:
                        i["done"] = done
                        i["message"] = msg

        def stopped():
            with QUEUE_LOCK:
                return QUEUE_STATE["stop"]

        if not claim_serie(cid):
            with QUEUE_LOCK:
                item["status"] = "erreur"
                item["error"] = "Une génération tourne déjà sur cette série."
            continue
        try:
            made = generer_serie(cid, c, count,
                                 progress=progress, stop_flag=stopped)
            register_made(cid, made)
            with QUEUE_LOCK:
                item["done"] = len(made)
                item["status"] = "arrete" if QUEUE_STATE["stop"] else "termine"
                item["message"] = "%d video(s)" % len(made)
        except Exception as e:                                  # noqa: BLE001
            with QUEUE_LOCK:
                item["status"] = "erreur"
                item["error"] = str(e)
        finally:
            release_serie(cid)
        try:
            sync_all_outputs()
        except Exception:                                       # noqa: BLE001
            pass



# ------------------------------------------------------------------
# HTTP
# ------------------------------------------------------------------

# ------------------------------------------------------------------
# Le niveau CAMPAGNE (base plateau.db) — voir plateau.py
# ------------------------------------------------------------------

# `open` lance l'application associee a un fichier. Le serveur n'ecoute
# que sur 127.0.0.1, mais on refuse quand meme ce qui sort du dossier
# personnel et ce qui est directement executable: une video ou un dossier,
# rien d'autre.
OPENABLE_DENY = {".app", ".sh", ".command", ".scpt", ".workflow",
                 ".pkg", ".dmg", ".terminal", ".jar", ".py"}


def list_fonds():
    """Images de fond disponibles, par ordre alphabetique.

    Lu a chaque appel plutot que mis en cache: on veut pouvoir glisser une
    image dans fonds/ et la voir arriver sans redemarrer le serveur. Le
    dossier contient au plus quelques fichiers, ca ne coute rien."""
    if not FONDS_DIR.is_dir():
        return []
    return sorted(f.name for f in FONDS_DIR.iterdir()
                  if f.is_file() and f.suffix.lower() in FOND_EXTS
                  and not f.name.startswith("."))


def save_avatar(raw_bytes, suffix=""):
    """Range une image en PNG carre-compatible dans avatars/, et renvoie
    son nom de fichier.

    La conversion passe par portable.convertir_image, qui essaie `sips`
    (macOS, seul a lire le HEIC de l'iPhone), puis Pillow, puis ffmpeg.
    On redimensionne au passage: une photo brute de 4 Mo n'a aucune raison
    de peser ca pour une pastille de 40 px.

    Renvoie (nom, None) ou (None, message d'erreur)."""
    AVATARS_DIR.mkdir(exist_ok=True)
    tmp = AVATARS_DIR / f".upload-{uuid.uuid4().hex[:8]}{suffix or '.bin'}"
    try:
        with open(tmp, "wb") as f:
            f.write(raw_bytes)
        name = f"av-{uuid.uuid4().hex[:10]}.png"
        err = portable.convertir_image(tmp, AVATARS_DIR / name, AVATAR_SIDE)
        if err:
            return None, err
        return name, None
    except OSError as e:
        return None, f"Écriture impossible : {e}"
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def fetch_image(url, timeout=20):
    """Telecharge une image depuis une URL http(s).

    Sert quand on glisse une image depuis une page web: le navigateur ne
    donne alors aucun fichier, juste une adresse, et il ne peut pas lire
    les octets lui-meme a cause du cloisonnement entre sites. C'est donc
    le serveur qui va la chercher."""
    import urllib.error
    import urllib.request
    if not re.match(r"^https?://", str(url or ""), re.I):
        return None, None, "Adresse invalide (http ou https attendu)."
    req = urllib.request.Request(str(url), headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(AVATAR_MAX_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return None, None, f"Téléchargement impossible : {e}"
    if len(data) > AVATAR_MAX_BYTES:
        return None, None, "Image trop lourde (plus de 25 Mo)."
    if not data:
        return None, None, "L'adresse n'a rien renvoyé."
    suffix = os.path.splitext(urlparse(str(url)).path)[1][:8] or ".bin"
    return data, suffix, None


def openable(raw):
    """Chemin sur lequel on accepte de lancer `open`, ou None."""
    if not raw:
        return None
    try:
        p = Path(os.path.expanduser(str(raw))).resolve()
    except OSError:
        return None
    if not p.exists():
        return None
    if not within(Path.home(), p):
        return None
    if p.suffix.lower() in OPENABLE_DENY:
        return None
    return str(p)


def serie_campaign_id(sid):
    """Campagne a laquelle une serie est rattachee, ou None."""
    c = load_serie(sid)
    cid = (c or {}).get("campaign_id")
    return int(cid) if str(cid or "").strip().isdigit() else None


# ------------------------------------------------------------------
# L'IA — Claude Code de la machine (voir ia.py) et la qualite des clips
# (voir qualite.py, qui ne coute rien)
# ------------------------------------------------------------------
# Les videos exemples deposees avant que la campagne existe. Une fois la
# campagne creee, l'exemple est COPIE dans sa serie (`exemple.<ext>`) avec
# une image par plan: c'est ce que le tri montre a Claude pour reconnaitre
# une categorie, et ce que la liste de tournage montre a celui qui filme.
EXEMPLES_DIR = ROOT / "exemples"
# Les contrats deposes a la creation d'une campagne (colonne `contrat`).
CONTRATS_DIR = ROOT / "contrats"
IA_JOBS = {}
IA_LOCK = threading.Lock()

# ------------------------------------------------------------------
# L'APP INSTALLEE : sa version, ses mises a jour, Claude, le modele des
# sous-titres. Une seule tache a la fois (`APP_TACHE`) : telecharger une
# mise a jour et un modele de 570 Mo en meme temps n'a aucun interet.
# ------------------------------------------------------------------
APP_TACHE = {"quoi": "", "etat": "", "message": "", "erreur": "", "resultat": ""}
APP_LOCK = threading.Lock()


def app_lancer(quoi, fonction):
    with APP_LOCK:
        if APP_TACHE["etat"] == "cours":
            raise ValueError("Une autre opération est en cours")
        APP_TACHE.update(quoi=quoi, etat="cours", message="", erreur="", resultat="")

    def fil():
        try:
            r = fonction(lambda m: APP_TACHE.update(message=m))
            APP_TACHE.update(etat="fini", resultat=str(r or ""))
        except Exception as e:                                  # noqa: BLE001
            APP_TACHE.update(etat="erreur", erreur=str(e))
    threading.Thread(target=fil, daemon=True).start()


# L'instant ou CE processus a demarre. Apres une construction, la page
# attend qu'il CHANGE avant de redonner la demande au Monteur (27/11) :
# attendre « que le plateau reponde » laissait parfois l'ANCIEN repondre,
# qui ne connaissait pas encore le reglage qu'on venait d'ajouter.
DEMARRE = time.time()


def app_etat():
    ok, raison = ia.disponible()
    return {"version": maj.version(), "installee": INSTALLEE, "demarre": DEMARRE,
            "code": str(CODE), "donnees": str(ROOT),
            "maj": maj.verifier(),
            "claude": {"ok": ok, "raison": raison},
            "sous_titres": {"whisper": bool(transcription.binaire()),
                            "modele": bool(transcription.modele())},
            "tache": dict(APP_TACHE),
            # Ce que la personne a ajoute a SON app (`fonctionnalites.py`).
            "fonctionnalites": [{k: f.get(k) for k in ("id", "demande", "reponse", "date")}
                                for f in fonctionnalites.liste()],
            "a_refaire": len(fonctionnalites.a_refaire()),
            "telephone": tel_etat()}


def terminal(commande):
    """Ouvre le Terminal du Mac sur une commande, pour ce qui demande la
    personne (se connecter a Claude, parler a Claude Code). L'app ne tape
    JAMAIS de mot de passe a sa place : elle ouvre la fenetre, c'est tout.
    La commande est passee a AppleScript en chaine echappee.

    Sous Windows : une console neuve (CREATE_NEW_CONSOLE) sur `cmd /k`,
    qui reste ouverte apres la commande — c'est la que Claude Code tourne."""
    if portable.WINDOWS:
        # La ligne de commande passe en CHAINE, telle quelle : en liste,
        # Python l'echappait (list2cmdline) et cmd recevait des \" — le
        # 19/11, « Connecter Claude » sur Windows affichait l'installation
        # sans la lancer, puis « \"C:\...\claude.exe\" n'est pas reconnu ».
        subprocess.Popen("cmd.exe /k " + commande, creationflags=0x00000010)
        return
    esc = commande.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.Popen(["osascript", "-e", 'tell application "Terminal"',
                      "-e", f'do script "{esc}"', "-e", "activate",
                      "-e", "end tell"])


def _sh(s):
    if portable.WINDOWS:
        return '"' + str(s).replace('"', '') + '"'
    return "'" + str(s).replace("'", "'\\''") + "'"


# L'installateur OFFICIEL de Claude Code, puis Claude lui-meme (il demande
# la connexion au compte au premier lancement).
if portable.WINDOWS:
    INSTALLER_CLAUDE = ('powershell -NoProfile -ExecutionPolicy Bypass -Command '
                        '"irm https://claude.ai/install.ps1 | iex" && '
                        '"%USERPROFILE%\\.local\\bin\\claude.exe"')
    ALLER = "cd /d "
else:
    INSTALLER_CLAUDE = "curl -fsSL https://claude.ai/install.sh | bash && ~/.local/bin/claude"
    ALLER = "cd "


# ------------------------------------------------------------------
# LES CODES D'ACCES (page « Accès »), pour celui qui DONNE l'app.
# Le branchement est dans `acces.txt` (une ligne `url=`, une `secret=`),
# pas dans l'interface — comme notion.txt et discord.txt — et ne part
# jamais dans une copie (verifie par les deux scripts d'emballage).
# Le service lui-meme est dans service-acces/.
# ------------------------------------------------------------------
ACCES_CONF = ROOT / "acces.txt"


def acces_conf():
    conf = {}
    try:
        for ligne in ACCES_CONF.read_text().splitlines():
            if "=" in ligne:
                k, v = ligne.split("=", 1)
                conf[k.strip()] = v.strip()
    except OSError:
        pass
    return conf if conf.get("url") and conf.get("secret") else None


def acces_appel(action, **champs):
    import urllib.error
    import urllib.request
    conf = acces_conf()
    if not conf:
        raise ValueError("Service des codes non branché (acces.txt)")
    req = urllib.request.Request(
        conf["url"].rstrip("/") + "/api/acces", method="POST",
        data=json.dumps(dict(champs, action=action)).encode(),
        headers={"Content-Type": "application/json", "X-Admin": conf["secret"],
                 "User-Agent": "Le-plateau"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("erreur")
        except ValueError:
            msg = ""
        raise ValueError(msg or f"Service des codes : erreur {e.code}")
    except urllib.error.URLError as e:
        raise ValueError(f"Service des codes injoignable ({e.reason})")


def ia_lancer(travail):
    """Lance `travail(progres)` dans un fil. -> identifiant du job, lu par
    GET /api/ia/jobs/<id>. A part de JOBS: ceux-la sont des generations,
    rattachees a une serie, et plusieurs ecrans les comptent."""
    jid = uuid.uuid4().hex[:12]
    with IA_LOCK:
        IA_JOBS[jid] = {"id": jid, "status": "running", "message": "Démarrage…",
                        "result": None, "error": ""}

    def progres(msg):
        with IA_LOCK:
            IA_JOBS[jid]["message"] = msg

    def fil():
        try:
            r = travail(progres)
            with IA_LOCK:
                IA_JOBS[jid].update(status="done", result=r, message="Terminé")
        except Exception as e:                                  # noqa: BLE001
            with IA_LOCK:
                IA_JOBS[jid].update(status="error", error=str(e), message="Erreur")

    threading.Thread(target=fil, daemon=True).start()
    return jid


# Une video exemple peut arriver en LIEN (Instagram, TikTok, YouTube
# Shorts…): coller l'adresse evite de la telecharger sur son telephone
# puis de la faire passer sur le Mac. `yt-dlp` est un programme a part,
# comme ffmpeg ou whisper-cli (`brew install yt-dlp`) — pas une
# bibliotheque. Sans lui, la case du lien le dit et le depot reste.
YTDLP_CANDIDATS = ("/opt/homebrew/bin/yt-dlp", "/usr/local/bin/yt-dlp")


def ytdlp():
    b = shutil.which("yt-dlp")
    if b:
        return b
    return next((c for c in YTDLP_CANDIDATS if os.access(c, os.X_OK)), None)


def telecharger_exemple(url, progres=None):
    """Le lien -> un fichier dans `exemples/`, comme un depot. -> nom."""
    b = ytdlp()
    if not b:
        raise ValueError("Pour coller un lien, installe yt-dlp : ouvre le Terminal et "
                         "tape « brew install yt-dlp ». Sinon, dépose la vidéo.")
    EXEMPLES_DIR.mkdir(exist_ok=True)
    base = EXEMPLES_DIR / f"{uuid.uuid4().hex[:8]}-lien"
    if progres:
        progres("Récupération de la vidéo…")
    # mp4 d'abord: un seul fichier, rien a recoller. Sinon la meilleure
    # image et le meilleur son, recolles en mp4 par ffmpeg.
    p = subprocess.run(
        [b, "--no-playlist", "--socket-timeout", "20", "--max-filesize", "300M",
         "-f", "b[ext=mp4]/bv*+ba/b", "--merge-output-format", "mp4",
         "--no-progress", "-o", str(base) + ".%(ext)s", url],
        capture_output=True, text=True, timeout=300)
    faits = sorted(EXEMPLES_DIR.glob(base.name + ".*"))
    f = next((x for x in faits if x.suffix.lower() in remixer.VIDEO_EXTS), None)
    if p.returncode or not f:
        for x in faits:
            x.unlink(missing_ok=True)
        err = (p.stderr or "").lower()
        if "login" in err or "private" in err or "rate-limit" in err or "cookies" in err:
            raise ValueError("Ce lien demande d'être connecté (compte privé ou "
                             "Instagram qui bloque) — télécharge la vidéo et dépose-la.")
        if "unsupported url" in err:
            raise ValueError("Ce lien n'est pas une vidéo que je sais récupérer.")
        raise ValueError("Impossible de récupérer la vidéo de ce lien — "
                         "dépose-la à la place.")
    if ia.duree(f) <= 0:
        f.unlink(missing_ok=True)
        raise ValueError("La vidéo récupérée est illisible — dépose-la à la place.")
    return f.name


def exemple_dir(cid):
    return SERIES_DIR / cid / "exemple"


def _nombre(v):
    try:
        return max(0.0, float(v or 0))
    except (TypeError, ValueError):
        return 0.0


def ia_categories(se):
    """[(nom, role, categorie proposee)], dans l'ordre."""
    split = se.get("format") == "split"
    cats = []
    for k in se.get("categories") or []:
        role = k.get("role") if split and k.get("role") in ("haut", "bas", "etape") else ""
        # PLUSIEURS « haut » sont permises depuis le 23/11 : elles se
        # relaient par leur duree (`relais`, voir remixer.split_fenetres).
        # Avant, la seconde etait jetee ici — les coupes devaient etre
        # notees a la main sur le clip du bas — et une video « reaction
        # puis un autre clip en haut » sortait avec une seule case.
        # PLUSIEURS « bas » aussi (23/11) : elles s'enchainent dans la
        # moitie basse, chacune en entier (remixer.bas_enchaine).
        nom = (str(k.get("nom") or "").strip() or f"Plan {len(cats) + 1}")[:40]
        cats.append((nom, role, k))
    return cats or [("Clips", "", {})]


# Ce que la proposition decide sur une categorie. Le reste (dossier, clips,
# calage, reglages par clip, clips masques) appartient a l'utilisateur et
# survit quand l'exemple arrive apres coup.
IA_SLOT_CLES = ("dur_min", "dur_max", "complet", "split_role", "captions", "relais",
                "text_pos", "son", "consigne", "script", "plans", "depart",
                "silences", "musique_ici", "zoom_anim", "transition", "transition_dur")


def mouvement_slot(slot, zoom=None, transition=None, duree=None):
    """Pose (ou retire) le ZOOM et la TRANSITION d'une categorie, bornes
    par le moteur (`remixer.zoom_du_slot`, `TRANSITIONS`). UNE seule
    entree pour les quatre chemins qui les reglent : la lecture de
    l'exemple, « Decris le montage », le Monteur et l'ecran. `zoom` =
    (de, a) ; None = on n'y touche pas. Une etape de split et les rails
    haut/bas n'en ont pas : ils passent tels quels."""
    hors = slot.get("split_role") in ("haut", "bas", "etape")
    if zoom is not None:
        z = None if hors else remixer.zoom_du_slot(
            {"zoom_anim": {"de": zoom[0], "a": zoom[1]}})
        if z:
            slot["zoom_anim"] = {"de": z[0], "a": z[1]}
        else:
            slot.pop("zoom_anim", None)
    if transition is not None:
        if transition in remixer.TRANSITIONS and not hors:
            slot["transition"] = transition
        else:
            slot.pop("transition", None)
            slot.pop("transition_dur", None)
    if duree is not None and slot.get("transition"):
        try:
            d = float(duree)
        except (TypeError, ValueError):
            d = 0.0
        if d > 0:
            slot["transition_dur"] = round(min(1.0, max(0.1, d)), 2)
        else:
            slot.pop("transition_dur", None)


def vitesse_slot(slot):
    """La vitesse FIXE de la categorie (×1,5…), ou 0 si elle suit le tirage
    de la serie. Une plage (min ≠ max) est une variation, pas un accelere."""
    try:
        lo, hi = float(slot.get("speed_min") or 0), float(slot.get("speed_max") or 0)
    except (TypeError, ValueError):
        return 0.0
    return round(hi, 2) if hi > 1.04 and abs(hi - (lo or hi)) < 0.005 else 0.0


def mouvement_dit(z, t, v=0.0):
    """La phrase d'un zoom / d'une transition / d'un accelere, pour
    « avant -> apres » et pour les pastilles du telephone."""
    out = []
    if v and v > 1.04:
        out.append("accéléré ×" + f"{v:g}".replace(".", ","))
    if z:
        de, a = (f"{x:g}".replace(".", ",") for x in z)
        out.append(f"plan resserré ×{de}" if abs(z[0] - z[1]) < 0.005
                   else f"zoom avant ×{de} → ×{a}" if z[1] > z[0]
                   else f"zoom arrière ×{de} → ×{a}")
    if t:
        out.append({"fondu": "entre en fondu enchaîné", "noir": "entre en fondu par le noir",
                    "flash": "entre par un flash blanc", "glisse": "entre en glissant"}[t])
    return out


def ia_poser(s, role, k):
    for x in IA_SLOT_CLES:
        s.pop(x, None)
    # Fonctionnalité ajoutée : Claude dit quels plans de l'exemple sont a
    # REPRENDRE tels quels (ecran de l'app, image du produit). Hors de
    # IA_SLOT_CLES expres : l'empreinte de la recette des series deja
    # montees ne doit pas changer.
    s.pop("reprendre_exemple", None)
    if k.get("reprendre") and role == "" and k.get("plans"):
        s["reprendre_exemple"] = 1
    # GREEN SCREEN (26/11) : la personne detouree par-dessus la video
    # principale — `reaction_vert`, la fonctionnalite construite le meme
    # jour. Hors de IA_SLOT_CLES, meme raison que `reprendre_exemple`.
    if "green_screen" in k:
        s.pop("reaction_vert", None)
        if k.get("green_screen") and role == "":
            s["reaction_vert"] = 1
    d = _nombre(k.get("duree"))
    delta = min(_nombre(k.get("delta")), d / 2) if d else 0.0
    if role == "haut":
        # Un rail du haut passe tel quel ; sa duree dit seulement quand il
        # passe la main au rail suivant (rien s'il est seul ou dernier).
        if d >= 0.3:
            s["relais"] = round(d, 2)
    elif role == "bas":
        pass                       # passe en entier: pas de duree
    elif role == "etape":
        s["dur_min"] = s["dur_max"] = round(d or remixer.SPLIT_ETAPE_DEFAUT, 2)
    elif k.get("complet"):
        s["complet"] = 1
    elif d:
        s["dur_min"] = round(max(0.3, d - delta), 2)
        # Un plan de moins de 0,3 s : le plancher du minimum depassait le
        # maximum (« 0,3–0,27 s »).
        s["dur_max"] = round(max(s["dur_min"], d + delta), 2)
    if role:
        s["split_role"] = role
    t = str(k.get("texte") or "").strip()
    if t:
        s["captions"] = [t[:300]]
    if k.get("position") in remixer.captions.POSITIONS:
        s["text_pos"] = k["position"]
    if k.get("son"):
        s["son"] = 1
    if str(k.get("consigne") or "").strip():
        s["consigne"] = str(k["consigne"]).strip()[:600]
    if str(k.get("script") or "").strip():
        s["script"] = str(k["script"]).strip()[:1500]
    # Ce que la LECTURE DU MONTAGE decide (22/11) : ce qui fixe la longueur
    # du plan (la parole -> silences coupes), ou la musique entre.
    if k.get("silences") in remixer.SILENCES and role not in ("haut", "bas", "etape"):
        s["silences"] = k["silences"]
    if k.get("musique_ici"):
        s["musique_ici"] = 1
    if k.get("miroir"):
        s["flip"] = 1
    # Zoom et transition lus dans l'exemple (23/11). La plupart du temps
    # il n'y en a pas : 1 et 1, "" — rien n'est pose.
    mouvement_slot(s, (_nombre(k.get("zoom_de")) or 1.0, _nombre(k.get("zoom_a")) or 1.0),
                   str(k.get("transition") or ""), _nombre(k.get("transition_duree")))
    # ACCELERE (23/11) : seulement quand le brief ou la personne le DIT —
    # il ne se voit pas dans une video (voir CLAUDE.md, « Les accélérés »).
    # Ni rails ni etapes d'un split : ils passent tels quels.
    vit = _nombre(k.get("vitesse"))
    if vit > 1.04 and role not in ("haut", "bas", "etape"):
        s["speed_min"] = s["speed_max"] = round(min(4.0, vit), 2)
    pl = [int(x) for x in (k.get("plans") or []) if str(x).isdigit()]
    if pl:
        s["plans"] = pl[:20]
    # La categorie part de son plan: on prend le clip depuis le debut,
    # comme le plan de l'exemple — un depart tire au sort couperait
    # l'action que la consigne demande de filmer.
    s["depart"] = "debut"
    return s


def _lien_ok(url):
    url = str(url or "").strip()[:500]
    return url if re.match(r"^https?://\S+$", url) else ""


def ia_attacher_exemple(c, fichier, plans, url=None):
    """L'exemple suit la serie, avec une image par plan (celle que le tri
    montre a Claude pour reconnaitre une categorie)."""
    src = EXEMPLES_DIR / safe_filename(fichier or "")
    if not fichier or not src.is_file():
        return
    d = exemple_dir(c["id"])
    if d.is_dir():
        for vieux in d.iterdir():
            vieux.unlink()
    d.mkdir(parents=True, exist_ok=True)
    dst = d / ("exemple" + src.suffix.lower())
    shutil.copy2(str(src), str(dst))
    bornes = []
    for i, pl in enumerate(plans or [], 1):
        try:
            a, b = float(pl["debut"]), float(pl["fin"])
        except (KeyError, TypeError, ValueError):
            bornes.append(None)
            continue
        img = ia.image(dst, a + (b - a) * 0.6)
        if img:
            (d / f"plan-{i}.jpg").write_bytes(img)
        # L'EXTRAIT du plan, coupe dans l'exemple (22/11 : « je veux pas
        # juste un texte, reprends la video et coupe-la au bon moment ») :
        # celui qui filme voit ou est la personne, dans quel decor, quel
        # geste. Avec le son — ce qui est dit fait partie de ce qu'on
        # recopie. Petit (640 de haut) : c'est une reference, pas un rush.
        ok = b - a > 0.05 and subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-i", str(dst), "-t", f"{b - a:.3f}",
             "-vf", "scale=-2:640", "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart",
             str(d / f"plan-{i}.mp4")], capture_output=True).returncode == 0
        bornes.append([round(a, 3), round(b, 3)] if ok else None)
    c.setdefault("ia", {})["exemple"] = dst.name
    # `plans` = les bornes de chaque extrait (None = pas d'extrait). Sa
    # presence dit a l'interface que les `plan-<n>.mp4` existent : une
    # serie d'avant n'a que les images.
    if any(bornes):
        c["ia"]["plans"] = bornes
    else:
        c["ia"].pop("plans", None)
    # Le lien d'origine (Instagram, TikTok) pour retourner voir la vraie
    # video d'un clic. None = on garde celui d'avant (une reanalyse); un
    # fichier depose a la main n'en a pas, on l'efface.
    if url is not None:
        if _lien_ok(url):
            c["ia"]["exemple_url"] = _lien_ok(url)
        else:
            c["ia"].pop("exemple_url", None)
    save_serie(c)


# Hauteur d'un bloc de l'editeur selon la position demandee, en fraction
# de la hauteur (le HAUT du texte). `None` = le haut par defaut de
# `editor_rendu`, le meme que `caption_y(..., "haut")`.
IA_BLOC_Y = {"haut": None, "milieu": 0.42, "bas": 0.70}


def ia_timeline(slots, parle=False):
    """La FRISE DE L'EDITEUR d'une serie montee par l'IA (demande du 18/11):
    les textes des categories deviennent des blocs, qu'on deplace et
    retouche ensuite a la main dans l'editeur au lieu d'une liste de
    champs.

    Un bloc s'accroche a une categorie, jamais a une seconde (voir
    `remixer.editor_fenetre`) : il part au debut de sa categorie et
    s'arrete au debut de la suivante qui porte un AUTRE texte. Des
    categories voisines au meme texte ne font qu'un bloc — un texte qui
    tient sur trois plans est un seul texte a l'ecran, il ne doit pas
    clignoter aux coupes. Le dernier va jusqu'au bout (`fin` vide).

    En split, seuls les plans d'accroche et les rails du haut portent des
    blocs : la bande garde ses etapes, c'est la forme du split.

    Les textes restent AUSSI sur leurs categories : eteindre l'editeur
    rend exactement la serie d'avant. `ia: True` marque une frise que
    personne n'a encore touchee — `ia_refaire` peut la refaire ; le
    premier enregistrement depuis l'editeur retire la marque."""
    # En split, le texte d'un rail du haut est celui de la BANDE (le moteur
    # l'y pose deja) : en faire aussi un bloc l'ecrivait deux fois.
    split = any(s.get("split_role") in ("haut", "bas") for s in slots)
    vus = [s for s in slots if s.get("split_role") in ((None, "") if split else (None, "", "haut"))]
    blocs, cours = [], None
    for s in vus:
        txt = ((s.get("captions") or [""])[0] or "").strip()
        if cours and txt and _norme(txt) == _norme(cours["texte"]):
            continue
        if cours:
            cours["fin"] = {"slot": s["id"], "off": 0.0}
            blocs.append(cours)
            cours = None
        if txt:
            cours = {"id": uuid.uuid4().hex[:8], "texte": txt[:200],
                     "debut": {"slot": s["id"], "off": 0.0},
                     "fin": {"slot": "", "off": 0.0},
                     "text_y": IA_BLOC_Y.get(s.get("text_pos") or "haut"),
                     "text_x": None, "caption_size": None, "caption_larg": None,
                     "caption_lead": None, "style": None}
    if cours:
        blocs.append(cours)
    # Une serie parlee garde ses sous-titres : quand l'editeur est allume,
    # ce sont SES captions qui les dessinent (les morceaux n'en ont plus).
    return {"actif": True, "ia": True, "blocs": blocs, "audios": [],
            "captions": {"actif": bool(parle), "voix": True, "clips": True,
                         "mots": 1, "caption_size": None, "caption_larg": None,
                         "text_y": None, "corr": {}}}


def ia_refaire(cid, prop, fichier, url=None, rapport=None):
    """La video exemple arrive APRES la campagne: ses categories remplacent
    celles devinees sur le brief. La n-ieme categorie proposee reprend la
    n-ieme case qui a un dossier — son id, son dossier et ses clips ne
    bougent pas, seuls nom, durees, textes et consigne changent. Une case
    en trop est retiree si elle est vide, gardee si elle a des clips (on ne
    jette jamais un clip sans demande)."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    se = prop.get("serie") or {}
    base = SERIES_DIR / cid
    anciennes = [x for x in c["slots"] if x.get("split_role") != "etape"]
    libres = list(anciennes)
    root = c.get("source_dir")
    slots = []
    for nom, role, k in ia_categories(se):
        if role == "etape":
            s = new_slot(nom)
        elif libres:
            # La case du MEME ROLE d'abord : une seconde « haut » qui
            # arrive ne doit pas reprendre la case du « bas » et ses clips.
            # Sans case du meme role, la premiere libre, comme avant.
            s = libres.pop(next((i for i, x in enumerate(libres)
                                 if (x.get("split_role") or "") == role), 0))
            s["name"] = nom
            # Un dossier encore VIDE prend le nouveau nom: sinon le Finder
            # montre « 2-Galère à se motiver » pour la case « Ouvrir l'app »,
            # et on y range les mauvais clips. Plein, il garde le sien.
            vieux = Path(s.get("path") or "")
            if (s.get("path") and vieux.is_dir() and within(CLIPS_DIR, vieux)
                    and not any(vieux.iterdir())):
                neuf = vieux.parent / folder_name(nom, len(slots) + 1)
                if neuf != vieux and not neuf.exists():
                    try:
                        vieux.rename(neuf)
                        s["path"] = str(neuf)
                    except OSError:
                        pass
        elif root and Path(root).is_dir():
            d = Path(root) / folder_name(nom, len(slots) + 1)
            d.mkdir(exist_ok=True)
            s = new_slot(d.name, str(d))
        else:
            s = new_slot(nom)
        slots.append(ia_poser(s, role, k))
    for s in libres:
        if remixer.slot_clips_all(base, s):
            slots.append(s)
        elif s.get("path"):
            try:
                if not os.listdir(s["path"]):
                    os.rmdir(s["path"])
            except OSError:
                pass
    c["slots"] = slots
    st = c["settings"]
    st["split"] = 1 if se.get("format") == "split" else 0
    if se.get("parle") and not st.get("parle"):
        st["parle"] = 1
        if not c.get("volume_choisi"):
            st.update(music_volume_min=0.1, music_volume_max=0.1)
    ia_reglages(c, prop)
    # La frise suit les nouvelles categories TANT QUE personne n'y a
    # touche : une frise retouchee a la main ne se jette pas.
    if not c.get("editor") or (c["editor"] or {}).get("ia"):
        c["editor"] = ia_timeline(slots, st.get("parle"))
    info = dict(c.get("ia") or {})
    for cle in ("tournage", "questions"):
        if prop.get(cle):
            info[cle] = [str(x)[:300] for x in prop[cle]][:40]
    if prop.get("resume"):
        info["resume"] = str(prop["resume"])[:1000]
    info["calage"] = ia_calage_lu(se)
    c["ia"] = info
    save_serie(c)
    ia_attacher_exemple(c, fichier, prop.get("plans"), url)
    ia_ranger_selon(cid, prop, rapport)
    ia_marquer(cid)
    return serie_detail(cid)


def ia_creer(prop, fichier, brief_texte="", brief_url="", exemple_url="", contrat=""):
    """Cree la campagne et sa serie a partir de la proposition RELUE par
    l'utilisateur. -> {"campaign_id", "serie_id"}."""
    ca = prop.get("campagne") or {}
    se = prop.get("serie") or {}
    nom_c = (str(ca.get("nom") or "").strip() or "Nouvelle campagne")[:80]

    nombre = _nombre
    camp = {"name": nom_c,
            "daily_target": str(int(nombre(ca.get("objectif_jour")))) if nombre(ca.get("objectif_jour")) else "",
            "pay_per_video": (f"{nombre(ca.get('paie_par_video')):g}"
                              if nombre(ca.get("paie_par_video")) else ""),
            "pay_cycle": ca.get("cycle_paie") if ca.get("cycle_paie") in ("hebdo", "2sem", "mensuel") else "",
            "base_pay": str(ca.get("base_pay") or "")[:200],
            "cpm": str(ca.get("cpm") or "")[:200],
            "min_vues": str(int(nombre(ca.get("min_vues")))) if nombre(ca.get("min_vues")) else "",
            "bonus": str(ca.get("bonus") or "")[:300],
            "frequency": str(ca.get("frequence") or "")[:200],
            "notes": str(ca.get("notes") or "")[:4000],
            # Seulement les comptes que le deal exige (relus et corriges
            # dans la proposition). Vide = pas dit, les quatre s'affichent.
            "plateformes": ",".join(k for k in ("ig", "tt", "yt", "fb")
                                    if k in (ca.get("plateformes") or []))}
    if contrat and (CONTRATS_DIR / contrat).is_file():
        camp["contrat"] = contrat
    if brief_texte.strip() or brief_url.strip():
        try:
            b = brief.construire(url=brief_url, texte=brief_texte)
            camp.update(brief_json=json.dumps(b, ensure_ascii=False),
                        brief_url=brief_url.strip(), brief_at=str(b["at"]))
        except Exception:                                       # noqa: BLE001
            # Le brief range est un plus: une page Notion illisible ne
            # doit pas empecher de creer la campagne.
            if brief_url.strip():
                camp["brief_url"] = brief_url.strip()
    camp_id = plateau.create_campaign(camp)
    info = {"resume": str(prop.get("resume") or "")[:1000],
            "tournage": [str(x)[:300] for x in (prop.get("tournage") or [])][:40],
            "questions": [str(x)[:300] for x in (prop.get("questions") or [])][:20]}
    info["calage"] = ia_calage_lu(se)
    c = ia_creer_serie(se, (str(se.get("nom") or "").strip() or nom_c), camp_id, info)
    ia_reglages(c, prop)
    save_serie(c)
    ia_attacher_exemple(c, fichier, prop.get("plans"), exemple_url)
    ia_marquer(c["id"])
    return {"campaign_id": camp_id, "serie_id": c["id"]}


def ia_creer_serie(se, nom_s, camp_id, info):
    """La serie d'une proposition de l'IA (categories, dossiers, frise).
    Partagee par la campagne « Avec l'IA » et « Decris le montage »."""
    split = se.get("format") == "split"
    cats = ia_categories(se)

    nom_s = str(nom_s or "Nouvelle série")[:80]
    a_filmer = [(n, k) for n, r, k in cats if r != "etape"]
    root, subs = make_serie_folders(nom_s, [n for n, _ in a_filmer])
    dossiers = iter(subs)
    slots = []
    for nom, role, k in cats:
        s = new_slot(nom) if role == "etape" else new_slot(*next(dossiers))
        slots.append(ia_poser(s, role, k))

    sid = f"{slugify(nom_s)}-{uuid.uuid4().hex[:6]}"
    reglages = dict(remixer.DEFAULT_SETTINGS)
    if se.get("parle"):
        reglages.update(parle=1, music_volume_min=0.1, music_volume_max=0.1)
    if split:
        reglages["split"] = 1
    c = {"id": sid, "name": nom_s,
         "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
         "slots": slots, "source_dir": root,
         "output_dir": make_output_folder(nom_s),
         "settings": reglages, "campaign_id": camp_id,
         "captions": [], "descriptions": [],
         "editor": ia_timeline(slots, reglages.get("parle")),
         "ia": info}
    if se.get("prise") and not split:
        c["prise"] = 1
    save_serie(c)
    return c


def ia_reglages(c, prop):
    """Les reglages de SERIE qu'une proposition de l'IA decide (description
    ou lecture de la video exemple) : taille et style du texte, musique,
    volume, ordre melange. Ecrits dans `c["settings"]`, pas enregistres."""
    r = prop.get("reglages") or {}
    st = c["settings"]
    if r.get("taille_texte"):
        st["caption_size"] = max(20, min(int(_nombre(r["taille_texte"])), 200))
    if r.get("style_texte") in ("contour", "pastille", "nu"):
        st["caption_style"] = r["style_texte"]
    if r.get("musique") is False:
        st["mute"] = 1
    elif r.get("musique") is True:
        st["mute"] = 0
    if (r.get("musique_volume") is not None and not st.get("parle")
            and not c.get("volume_choisi")):
        v = round(max(0.0, min(_nombre(r["musique_volume"]), 3.0)), 2)
        st["music_volume_min"] = st["music_volume_max"] = v
    if r.get("melanger_ordre") is not None:
        st["shuffle_slots"] = bool(r["melanger_ordre"])


def ia_decrire_creer(prop, nom, camp_id):
    """« Decris le montage » (21/11) : la serie decrite par Claude, creee
    telle quelle — comme le Monteur, l'app FAIT, on corrige apres. Les
    reglages decrits passent sur ce qui existe ; ce qui n'existe pas
    revient dans `manque`, que l'interface propose de construire."""
    se = prop.get("serie") or {}
    camp_id = int(camp_id) if str(camp_id or "").isdigit() and plateau.campaign(int(camp_id)) else None
    info = {"resume": str(prop.get("resume") or "")[:1000],
            "tournage": [str(x)[:300] for x in (prop.get("tournage") or [])][:40],
            "decrit": True}
    c = ia_creer_serie(se, (str(nom or "").strip() or str(prop.get("nom") or "").strip()
                            or "Nouvelle série"), camp_id, info)
    # Ce que la proposition de campagne ne porte pas : options par
    # categorie (dans le meme ordre que les categories proposees, etapes
    # comprises — `ia_categories` les garde) et reglages de la serie.
    for sl, k in zip(c["slots"], se.get("categories") or []):
        if k.get("miroir"):
            sl["flip"] = 1
        if k.get("musique_ici"):
            sl["musique_ici"] = 1
        if k.get("silences") in remixer.SILENCES:
            sl["silences"] = k["silences"]
    ia_reglages(c, prop)
    st = c["settings"]
    if st.get("parle"):
        regles = []
        for x in (prop.get("images_mots") or [])[:40]:
            mot = str((x or {}).get("mot") or "").strip()[:60]
            if mot:
                regle = {"mot": mot, "fin": "suivant" if x.get("fin") == "suivant" else "phrase",
                         "dossier": str(images_dir(c["name"], mot, creer=True))}
                # Fonctionnalité ajoutée : place et taille de l'image du mot.
                if x.get("place") in remixer.IMAGE_PLACES and x["place"] != "tete":
                    regle["place"] = x["place"]
                if isinstance(x.get("taille"), (int, float)) and x["taille"] > 0:
                    regle["taille"] = round(min(1.0, max(0.2, float(x["taille"]))), 2)
                regles.append(regle)
        if regles:
            c["images_regles"] = regles
    save_serie(c)
    return {"serie_id": c["id"], "resume": info["resume"],
            "manque": [str(x)[:300] for x in (prop.get("manque") or [])][:10]}


def brief_en_texte(b, sep="\n"):
    """Le brut d'un brief range (`brief.construire`) redevenu du texte.
    Chaque ligne y est [profondeur, texte]: l'indentation de Notion."""
    return sep.join((x[1] if isinstance(x, (list, tuple)) else str(x))
                    for x in (b or {}).get("brut") or [])


# ------------------------------------------------------------------
# UNE QUESTION SUR LA CAMPAGNE (23/11) — voir `ia.question_campagne`
# ------------------------------------------------------------------
# Ce que la campagne a d'ECRIT : son brief, son contrat, sa fiche. Les
# identifiants et les mots de passe des comptes n'en font pas partie —
# ils ne partent jamais a Claude.
FICHE_QUESTION = (("name", "Nom"), ("plateformes", "Plateformes où poster (ig, tt, yt, fb)"),
                  ("daily_target", "Objectif de vidéos par jour"), ("frequency", "Rythme"),
                  ("base_pay", "Paie de base"), ("pay_per_video", "Paie par vidéo"),
                  ("revenu_mois", "Forfait par mois"), ("min_vues", "Vues minimum pour être payé"),
                  ("bonus", "Bonus"), ("cpm", "CPM"), ("pay_cycle", "Cycle de paiement"),
                  ("pay_anchor", "Une date de paiement connue"),
                  ("tt_handle", "Compte TikTok"), ("ig_handle", "Compte Instagram"),
                  ("yt_handle", "Compte YouTube"), ("fb_handle", "Compte Facebook"),
                  ("statut", "Ce qu'il reste à faire (statut)"),
                  ("convo_url", "Conversation avec le client"), ("convo_ou", "Conversation avec le client"),
                  ("notes", "Règles notées"))
_BRIEF_FRAIS = {}            # adresse du brief -> (heure, texte)
BRIEF_FRAIS_S = 900


def camp_matiere(camp):
    """-> {"brief", "contrat", "fiche", "frais"}. Le brief est RELU A SA
    SOURCE quand il a une adresse (un quart d'heure de cache) : le client
    le modifie sans prevenir, et le brut garde en base date du jour ou on
    l'a range — avant le 23/11 il n'avait ni les tableaux ni les liens
    caches derriere des mots. Source injoignable : le brut de la base."""
    url, frais, texte = str(camp.get("brief_url") or "").strip(), False, ""
    if url:
        vu = _BRIEF_FRAIS.get(url)
        if vu and time.time() - vu[0] < BRIEF_FRAIS_S:
            texte, frais = vu[1], True
        else:
            try:
                texte = brief_en_texte(brief.construire(url=url))
                _BRIEF_FRAIS[url] = (time.time(), texte)
                frais = True
            except Exception:                               # noqa: BLE001
                texte = ""
    if not texte:
        try:
            texte = brief_en_texte(json.loads(camp.get("brief_json") or "{}"))
        except ValueError:
            texte = ""
    contrat = ""
    if camp.get("contrat"):
        f = CONTRATS_DIR / safe_filename(camp["contrat"])
        if f.is_file():
            try:
                contrat = brief.lire_contrat(f) or ""
            except Exception:                               # noqa: BLE001
                contrat = ""
    fiche = "\n".join(f"{lib} : {camp[k]}" for k, lib in FICHE_QUESTION
                      if str(camp.get(k) or "").strip() and str(camp.get(k)) != "0")
    return {"brief": texte[:150000], "contrat": contrat[:80000], "fiche": fiche, "frais": frais}


def _serre(t):
    """Un texte ramene a ses lettres et ses chiffres, pour retrouver une
    citation malgre les espaces, les guillemets courbes et la casse."""
    return re.sub(r"[^0-9a-zà-ÿ$€%]+", " ", str(t or "").lower()).strip()


def camp_question(camp_id, question, historique=()):
    """Repond a une question sur la campagne, et VERIFIE les citations :
    un extrait que Claude dit recopier doit se retrouver dans le document.
    Celui qui ne s'y retrouve pas est retire — et si plus rien ne tient la
    reponse, on le dit (`douteux`)."""
    camp = plateau.campaign(int(camp_id))
    if not camp:
        raise ValueError("Campagne introuvable")
    m = camp_matiere(camp)
    if not (m["brief"] or m["contrat"] or m["fiche"]):
        return {"reponse": "Cette campagne n'a ni brief, ni contrat, ni fiche remplie.",
                "trouve": False, "sources": [], "douteux": False, "lu": {"brief": 0, "contrat": 0}}
    r = ia.question_campagne(question, m["brief"], m["contrat"], m["fiche"], historique)
    serres = {k: _serre(m[k]) for k in ("brief", "contrat", "fiche")}
    sources = []
    for x in (r.get("sources") or [])[:6]:
        ou, ext = x.get("ou"), str(x.get("extrait") or "").strip()
        # Une citation abregee par « … » : chaque morceau doit s'y trouver.
        bouts = [b for b in (_serre(p) for p in re.split(r"…|\.\.\.", ext)) if len(b) >= 8]
        if ou in serres and bouts and all(b in serres[ou] for b in bouts):
            sources.append({"ou": ou, "extrait": ext[:400]})
        elif bouts:
            # Le bon passage, attribue au mauvais document ?
            autre = next((k for k in serres if all(b in serres[k] for b in bouts)), None)
            if autre:
                sources.append({"ou": autre, "extrait": ext[:400]})
    trouve = bool(r.get("trouve"))
    return {"reponse": str(r.get("reponse") or "")[:3000], "trouve": trouve, "sources": sources,
            "douteux": trouve and not sources,
            "lu": {"brief": len(m["brief"]), "contrat": len(m["contrat"]), "frais": m["frais"]}}


def ia_scripts(cid, progres):
    """Ecrit `script` sur chaque categorie filmee de la serie : brief de la
    campagne, paroles de la video exemple si elle en a, consignes et
    textes. Un script deja ecrit (a la main) n'est pas remplace."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    camp = plateau.campaign(int(c["campaign_id"])) if str(c.get("campaign_id") or "").isdigit() else None
    texte = ""
    if camp and camp.get("brief_json"):
        try:
            texte = brief_en_texte(json.loads(camp["brief_json"]))
        except ValueError:
            texte = ""
    cats = [{"id": s["id"], "nom": s.get("name") or "", "consigne": s.get("consigne") or "",
             "texte": " / ".join(s.get("captions") or []), "son": bool(s.get("son"))}
            for s in c["slots"] if s.get("split_role") != "etape" and not s.get("script")]
    if not cats:
        return {"n": 0}
    paroles = ""
    ex = (c.get("ia") or {}).get("exemple")
    if ex and (exemple_dir(cid) / ex).is_file():
        progres("Écoute de la vidéo exemple…")
        f = exemple_dir(cid) / ex
        paroles = ia.paroles_par_plan(str(f), ia.plans(str(f)))
    progres("Claude écrit le script…")
    faits = ia.ecrire_scripts(texte, cats, paroles)
    # Relue juste avant d'ecrire : l'appel a dure ~30 s, on a pu toucher
    # a la serie pendant ce temps.
    c = load_serie(cid)
    n = 0
    for s in c["slots"]:
        t = (faits.get(s["id"]) or "").strip()[:1500]
        if t and not s.get("script"):
            s["script"] = t
            n += 1
    save_serie(c)
    return {"n": n}


# Ce qui appartient aux CLIPS de la serie d'origine, pas a sa recette :
# les reglages et reperes notes sous un NOM de fichier, les clips masques,
# les remarques du tri. Une copie aux dossiers vides n'en a que faire.
DUP_SLOT_RETIRER = ("path", "par_clip", "sync", "hidden", "linked", "retirable", "missing", "clips", "usable",
                    "exemple_plage", "exemple_src")   # (Fonctionnalité ajoutée : recalcules au chargement)
DUP_SERIE_RETIRER = ("remarques", "auto_jour", "auto_demain", "auto_pas", "auto_plafond",
                     "auto_palier_jour", "buffer_comptes", "archive", "paused", "off",
                     "music_camp_dir", "badges_dir", "prises_faites")


def serie_dupliquer(src, nom=""):
    """-> la nouvelle serie. Memes identifiants de categories : la frise
    de l'editeur (`editor.blocs` accroches a `slot`) et les voix off
    restent valables telles quelles. L'envoi auto vers Buffer n'est PAS
    copie : deux series qui publient pareil sur le meme compte, c'est un
    doublon en ligne."""
    import copy
    c = copy.deepcopy(src)
    nom = nom or f"{src['name']} 2"
    c["name"] = nom
    c["id"] = f"{slugify(nom)}-{uuid.uuid4().hex[:6]}"
    c["created"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    for k in DUP_SERIE_RETIRER:
        c.pop(k, None)
    a_filmer = [sl for sl in c["slots"] if sl.get("split_role") != "etape"]
    # Sans le numero de tete : `make_serie_folders` numerote lui-meme, et
    # « 1-Accroche » devenait le dossier « 1-1-Accroche ».
    root, subs = make_serie_folders(nom, [re.sub(r"^\d+\s*[-_.]\s*", "", sl["name"]) or sl["name"]
                                          for sl in a_filmer])
    dossiers = dict(zip([sl["id"] for sl in a_filmer], subs))
    for sl in c["slots"]:
        for k in DUP_SLOT_RETIRER:
            sl.pop(k, None)
        if sl["id"] in dossiers:
            sl["path"] = dossiers[sl["id"]][1]
    c["source_dir"] = root
    c["output_dir"] = make_output_folder(nom)
    save_serie(c)
    # La video exemple et les voix off suivent : ce sont la reference et
    # une partie du montage, pas des rushes.
    for sous in ("exemple", "voix"):
        d = SERIES_DIR / src["id"] / sous
        if d.is_dir():
            shutil.copytree(d, SERIES_DIR / c["id"] / sous, dirs_exist_ok=True)
    return c


def vrac_dir(cid):
    """Les clips deposes « en vrac », pas encore ranges. Dans la serie et
    pas dans `clips/`: ce ne sont pas encore des rushes d'une categorie."""
    return SERIES_DIR / cid / "vrac"


def dossier_categorie(cid, slot):
    lie = Path(slot["path"]) if slot.get("path") else None
    if lie and lie.is_dir():
        return lie
    return SERIES_DIR / cid / "slots" / slot["id"]


def image_categorie(cid, c, slot):
    """L'image qui montre a Claude a quoi ressemble la categorie: le plan
    de l'exemple s'il y en a un, sinon un clip deja range."""
    for n in slot.get("plans") or []:
        f = exemple_dir(cid) / f"plan-{n}.jpg"
        if f.is_file():
            return f.read_bytes()
    clips = remixer.slot_clips(SERIES_DIR / cid, slot)
    if clips:
        d = ia.duree(clips[0]) or 1.0
        return ia.image(clips[0], d * 0.5)
    return None


def ranger_clip(cid, slot, f):
    """Deplace un clip du vrac dans sa categorie. -> son nouveau chemin."""
    dd = dossier_categorie(cid, slot)
    dd.mkdir(parents=True, exist_ok=True)
    nom = Path(f).name
    dest, i = dd / nom, 1
    while dest.exists():
        dest = dd / f"{Path(nom).stem}-{i}{Path(nom).suffix}"
        i += 1
    shutil.move(str(f), str(dest))
    remixer.make_thumbnail(str(dest), str(SERIES_DIR / cid / "thumbs" / (dest.name + ".jpg")))
    return dest


def ia_trier(cid, progres):
    """Range les clips du vrac dans leur categorie. Ce qui n'a pas de
    categorie sure RESTE dans le vrac: un clip mal range s'ecrirait dans
    des dizaines de videos avant qu'on s'en apercoive."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    vd = vrac_dir(cid)
    clips = sorted(remixer.list_media(str(vd), remixer.VIDEO_EXTS)) if vd.is_dir() else []
    if not clips:
        return {"ranges": [], "restes": []}
    cats = [s for s in c["slots"] if not s.get("off") and s.get("split_role") != "etape"]
    if not cats:
        raise ValueError("Cette série n'a aucune catégorie à remplir")
    progres("Mesure de la qualité…")
    mesures = {str(f): qualite.mesure_en_cache(f) for f in clips}
    if len(cats) == 1:
        tri = {os.path.basename(str(f)): {"categorie": cats[0]["id"], "confiance": 1.0,
                                          "remarque": ""} for f in clips}
    else:
        refs = [{"id": s["id"], "nom": s["name"], "consigne": s.get("consigne", ""),
                 "image": image_categorie(cid, c, s)} for s in cats]
        tri = ia.trier(refs, clips, progres)
    par_id = {s["id"]: s for s in cats}
    ranges, restes = [], []
    remarques = c.get("remarques") or {}
    for f in clips:
        nom = os.path.basename(str(f))
        t = tri.get(nom) or {}
        s = par_id.get(t.get("categorie"))
        av = qualite.avertissements(mesures.get(str(f)),
                                    float((s or {}).get("dur_max") or 0),
                                    bool((s or {}).get("son")))
        if t.get("remarque"):
            av.append(t["remarque"])
        # UN CLIP DIFFERENT DE L'EXEMPLE SE RANGE QUAND MEME (23/11, un
        # etudiant « pas capable de mettre ses clips sous pretexte qu'ils
        # sont differents du demo »). Avant, sous 0,4 de certitude le clip
        # restait en attente — et l'ecran simple n'offrait rien d'evident
        # pour le placer soi-meme. Des que Claude nomme une partie, le clip
        # y va, avec « a verifier » ; on le deplace d'un geste s'il s'est
        # trompe. Seul un clip sans AUCUNE partie proposee reste a placer.
        if not s:
            restes.append({"clip": nom, "avert": av,
                           "raison": "À placer toi-même : glisse-le dans une partie"})
            continue
        if float(t.get("confiance") or 0) < 0.4:
            av.append("Rangé sans certitude — vérifie")
        dest = ranger_clip(cid, s, f)
        if t.get("remarque"):
            remarques[dest.name] = t["remarque"]
        ranges.append({"clip": dest.name, "categorie": s["name"], "avert": av})
    if remarques:
        c = load_serie(cid)
        c["remarques"] = remarques
        save_serie(c)
    return {"ranges": ranges, "restes": restes}


# ------------------------------------------------------------------
# LE MONTAGE SE DECIDE AVEC LES CLIPS (23/11) — voir ia.CONSIGNES_CLIPS
# ------------------------------------------------------------------
# Au-dela, le message devient trop gros et la serie est de toute facon
# installee : on range seulement.
CLIPS_VUS_MAX = 20


# LES CONSIGNES AU MONTEUR (26/11, « quand on ajoute une série, quand on
# ajoute une vidéo exemple, faut qu'on puisse aussi parler au monteur direct
# pour pas qu'il fasse quelque chose qu'on veut pas »). Ecrites AVANT que
# Claude regarde quoi que ce soit — a la creation de la serie, a cote de la
# video exemple — et gardees sur la serie (`consignes`) : elles valent pour
# CHAQUE lecture qui suit (exemple, calque, reglage on the spot, script,
# conversation). Ce n'est pas le fil du monteur : le fil sert a corriger
# apres coup, les consignes a ne pas avoir a corriger.
CONSIGNES_MAX = 2000


def consignes_texte(c, titre=True):
    """Les consignes de la serie, prêtes a coller dans une demande a Claude."""
    t = str((c or {}).get("consignes") or "").strip()
    if not t:
        return ""
    if not titre:
        return t
    return ("\n\nCONSIGNES DE LA PERSONNE POUR CETTE SÉRIE — elles passent AVANT la vidéo "
            "exemple et le brief : applique ce qu'elles demandent, ne fais rien qu'elles "
            "interdisent, et si l'une est impossible dis-le au lieu de faire autre chose :\n" + t)


def consignes_poser(cid, texte):
    """Enregistre les consignes de la serie (vide = retirees)."""
    c = load_serie(cid)
    if not c:
        return
    t = str(texte or "").strip()[:CONSIGNES_MAX]
    if t == str(c.get("consignes") or "").strip():
        return
    if t:
        c["consignes"] = t
    else:
        c.pop("consignes", None)
    save_serie(c)


def exemple_brief(c):
    """Ce que l'analyse d'un exemple lit de la campagne : le brief range et
    les regles notees — et les consignes de la serie, qui passent devant."""
    camp = (plateau.campaign(int(c["campaign_id"]))
            if str(c.get("campaign_id") or "").isdigit() else None) or {}
    try:
        b = json.loads(camp.get("brief_json") or "{}")
    except ValueError:
        b = {}
    t = brief_en_texte(b) or ""
    if camp.get("notes"):
        t += "\n\nRègles notées sur la campagne :\n" + camp["notes"]
    t = t if t.strip() else f"(pas de brief) Série « {c['name']} »"
    return t + consignes_texte(c)


def ia_clips_serie(cid, c):
    """[(chemin, categorie | None)] : le vrac d'abord, puis ce qui est deja
    range. Ni les etapes (pas de clip) ni les incrustations."""
    out = []
    vd = vrac_dir(cid)
    if vd.is_dir():
        out += [(Path(f), None) for f in sorted(remixer.list_media(str(vd), remixer.VIDEO_EXTS))]
    for s in c["slots"]:
        if s.get("split_role") == "etape" or s.get("incrust"):
            continue
        out += [(Path(f), s) for f in remixer.slot_clips_all(SERIES_DIR / cid, s)]
    return out


def ia_fiches_clips(cid, progres=None):
    """Les clips de la serie tels que Claude les voit a cote de l'exemple :
    deux images, la duree, ce qui y est dit (transcription DEJA en cache
    seulement — on n'en lance pas) et la case ou ils sont. [] s'il n'y en a
    pas, ou trop pour un seul message."""
    c = load_serie(cid)
    if not c or c.get("prise"):
        return []
    clips = ia_clips_serie(cid, c)
    if not clips or len(clips) > CLIPS_VUS_MAX:
        return []
    if progres:
        progres(f"Je regarde tes {len(clips)} clip{'s' if len(clips) > 1 else ''}…")
    fiches = []
    for f, sl in clips:
        d = ia.duree(str(f)) or 1.0
        mots = transcription.en_cache(str(f)) or []
        fiches.append({
            "nom": f.name, "duree": d, "ou": (sl or {}).get("name", ""),
            "dit": " ".join(m[0] for m in mots),
            "images": [(f"Clip « {f.name} » ({d:.1f} s) — début", ia.image(str(f), d * 0.25)),
                       (f"Clip « {f.name} » — fin", ia.image(str(f), d * 0.75))]})
    return fiches


def ia_ranger_selon(cid, prop, rapport=None):
    """Met chaque clip dans la categorie que Claude lui a donnee
    (`rangement` de la proposition). Vient juste apres `ia_refaire` : les
    categories proposees sont les premieres de la serie, dans l'ordre.
    Un clip ne se perd jamais : sans categorie, il reste ou il est. Ses
    reglages (decoupe, calage) le suivent. Une ancienne case que le
    rangement a videe est retiree."""
    rg = prop.get("rangement") or []
    c = load_serie(cid)
    if not rg or not c:
        return
    se = prop.get("serie") or {}
    cats = ia_categories(se)
    cibles = c["slots"][:len(cats)]
    rang = {id(k): j for j, (_n, _r, k) in enumerate(cats)}
    cible_de = {i + 1: cibles[rang[id(k)]]
                for i, k in enumerate(se.get("categories") or [])
                if id(k) in rang and rang[id(k)] < len(cibles)}
    ou = {}
    for f, sl in ia_clips_serie(cid, c):
        ou.setdefault(f.name, (f, sl))
    ranges, restes = [], []
    remarques = c.get("remarques") or {}
    for r in rg:
        nom = os.path.basename(str(r.get("clip") or ""))
        if nom not in ou:
            continue
        f, src = ou.pop(nom)
        try:
            dest = cible_de.get(int(r.get("categorie") or 0))
        except (TypeError, ValueError):
            dest = None
        if dest is not None and dest.get("split_role") == "etape":
            dest = None
        note = str(r.get("remarque") or "").strip()[:200]
        av = []
        if src is None:
            av = qualite.avertissements(qualite.mesure_en_cache(f),
                                        float((dest or {}).get("dur_max") or 0),
                                        bool((dest or {}).get("son")))
            if note:
                av.append(note)
        if dest is None:
            if src is None:
                restes.append({"clip": nom, "avert": av,
                               "raison": (note + " — " if note else "")
                               + "à placer toi-même : glisse-le dans une partie"})
            continue
        if src is not None and src["id"] == dest["id"]:
            continue                                    # deja a sa place
        # Un dossier lie HORS de clips/ (Drive, disque externe) : on n'y
        # deplace rien, la regle de toujours.
        if src is not None and not (within(SERIES_DIR / cid, f) or within(CLIPS_DIR, f)):
            continue
        try:
            neuf = ranger_clip(cid, dest, f)
        except OSError:
            continue
        if src is not None:
            for cle in ("par_clip", "sync"):
                v = (src.get(cle) or {}).pop(nom, None)
                if v is not None:
                    dest.setdefault(cle, {})[neuf.name] = v
            if isinstance(src.get("hidden"), list) and nom in src["hidden"]:
                src["hidden"].remove(nom)
        if note:
            remarques[neuf.name] = note
        ranges.append({"clip": neuf.name, "categorie": dest["name"], "avert": av})
    # Les anciennes cases gardees « parce qu'elles avaient des clips » et
    # que le rangement vient de vider.
    garde = []
    for k, sl in enumerate(c["slots"]):
        if (k >= len(cats) and sl.get("split_role") != "etape"
                and not remixer.slot_clips_all(SERIES_DIR / cid, sl)):
            pth = Path(sl.get("path") or "")
            if sl.get("path") and pth.is_dir() and within(CLIPS_DIR, pth):
                try:
                    if not any(pth.iterdir()):
                        pth.rmdir()
                except OSError:
                    pass
            continue
        garde.append(sl)
    c["slots"] = garde
    if remarques:
        c["remarques"] = remarques
    save_serie(c)
    if rapport is not None:
        rapport.update(ranges=ranges, restes=restes)


def ia_empreinte(c):
    """L'empreinte de la RECETTE (categories et ce que l'IA y regle), pour
    savoir si quelqu'un l'a retouchee depuis."""
    brut = json.dumps([[s.get("id"), s.get("name"), s.get("off"), s.get("min"), s.get("max")]
                       + [s.get(k) for k in IA_SLOT_CLES] for s in c.get("slots", [])],
                      sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(brut.encode("utf-8")).hexdigest()[:16]


def ia_marquer(cid):
    """Note que la recette est celle que Claude vient de poser. Tant
    qu'elle n'a pas bouge, des clips qui arrivent peuvent la faire refaire
    (`ia_clips_arrives`) ; retouchee a la main ou par une precision, elle
    ne se refait plus toute seule."""
    c = load_serie(cid)
    if c:
        c.setdefault("ia", {})["recette"] = ia_empreinte(c)
        save_serie(c)


def ia_clips_arrives(cid, progres):
    """« Deposer tous les clips ». Si la serie a sa video exemple et que
    personne n'a retouche la recette, Claude RELIT l'exemple en regardant
    les clips : il decide du montage avec ce qui a ete filme et range
    chaque clip lui-meme. Sinon (pas d'exemple, recette retouchee, serie
    deja pleine, pas de Claude) : le tri de toujours, dans les cases."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    ex = next(iter(sorted(exemple_dir(cid).glob("exemple.*"))), None) \
        if exemple_dir(cid).is_dir() else None
    vd = vrac_dir(cid)
    neufs = remixer.list_media(str(vd), remixer.VIDEO_EXTS) if vd.is_dir() else []
    intacte = (c.get("ia") or {}).get("recette") == ia_empreinte(c)
    if not (ex and neufs and intacte and not c.get("prise") and ia.disponible()[0]):
        return ia_puis_moments(cid, ia_trier(cid, progres), progres)
    fiches = ia_fiches_clips(cid, progres)
    if not fiches:
        return ia_puis_moments(cid, ia_trier(cid, progres), progres)
    progres("Mesure de la qualité…")
    for f in neufs:
        qualite.mesure_en_cache(f)
    # Meme chemin que « Réanalyser » : l'exemple repart comme un depot.
    EXEMPLES_DIR.mkdir(exist_ok=True)
    nom = f"{uuid.uuid4().hex[:8]}-clips{ex.suffix.lower()}"
    shutil.copy2(str(ex), str(EXEMPLES_DIR / nom))
    try:
        prop = ia.proposer_campagne(exemple_brief(c), str(EXEMPLES_DIR / nom),
                                    progres, clips=fiches)
    except Exception:                                           # noqa: BLE001
        # Claude en panne ou limite atteinte : les clips ne restent pas en
        # plan, on les range comme avant.
        return ia_trier(cid, progres)
    rapport = {"ranges": [], "restes": []}
    ia_refaire(cid, prop, nom, None, rapport)
    rapport["resume"] = str(prop.get("resume") or "")[:600]
    rapport["monte"] = True
    return ia_puis_moments(cid, rapport, progres)


def ia_puis_moments(cid, rapport, progres):
    """Les clips qui viennent d'etre ranges sont REGARDES : Claude garde la
    partie utile de chacun (pas l'installation de la camera, pas la fin).
    Une panne ici ne defait pas le rangement."""
    try:
        if ia.disponible()[0] and rapport.get("ranges"):
            faits = {x["clip"]: x for x in ia_moments(cid, progres, neufs=True)}
            for x in rapport["ranges"]:
                if x["clip"] in faits:
                    x["garde"] = moments_dit(faits[x["clip"]])
                    if faits[x["clip"]].get("raison"):
                        x["garde"] += " — " + faits[x["clip"]]["raison"]
    except Exception:                                           # noqa: BLE001
        pass
    # Le CALAGE d'un split, quand l'exemple en montre un : les clips jamais
    # reperes seulement.
    try:
        if ia.disponible()[0]:
            cal = {x["clip"]: x for x in ia_calage(cid, progres, etapes=False, neufs=True)}
            for x in rapport.get("ranges") or []:
                if x["clip"] in cal:
                    x["garde"] = (x.get("garde", "") + " · " if x.get("garde") else "") + cal[x["clip"]]["dit"]
    except Exception:                                           # noqa: BLE001
        pass
    return rapport


# ------------------------------------------------------------------
# LE CALAGE D'UN SPLIT (23/11) — voir ia.CONSIGNES_INSTANTS
# ------------------------------------------------------------------
CALAGE_MAX = 40             # clips regardes par passage


def ia_calage_lu(se):
    """Le rendez-vous que Claude a lu dans la video exemple ({} s'il n'y en
    a pas) : `ia_calage` s'en sert pour chaque clip depose."""
    k = se.get("calage") or {}
    if se.get("format") != "split":
        return {}
    out = {x: str(k.get(x) or "").strip()[:300] for x in ("moment_bas", "moment_haut")}
    return out if out["moment_bas"] and out["moment_haut"] else {}


# Sans rendez-vous dit ni lu dans l'exemple, on cherche quand meme le plus
# courant : si le clip n'a rien de tel, Claude repond « pas trouve » et rien
# n'est pose.
CALAGE_BAS = ("le MOMENT FORT de cette vidéo, celui qui fait réagir : l'instant précis où "
              "quelque chose arrive d'un coup (un but, un point marqué, un gain ou un résultat "
              "qui s'affiche, une chute, une révélation, un avant/après, une réponse qui tombe)")
CALAGE_HAUT = ("l'instant où la personne commence à RÉAGIR (son visage ou son corps change "
               "d'un coup : elle crie, rit, sursaute, lève les bras, se prend la tête)")
CALAGE_COUPE = ("l'instant où la vidéo change complètement de sujet : elle quitte sa première "
                "séquence pour une autre (une autre scène, un autre écran, une démo)")


def ia_calage(cid, progres=None, moment_bas=None, moment_haut=None, etapes=None,
              neufs=False):
    """Pose les REPERES DE SYNCHRO d'un split, en regardant les clips :
      `ancre`   sur chaque clip de la PREMIERE categorie « bas » : l'instant
                du rendez-vous (`moment_bas`) ;
      `depart`  sur chaque clip de la PREMIERE categorie « haut » : ce qui
                doit tomber dessus (`moment_haut`) ;
      `coupes`  sur chaque clip du bas quand il n'y a qu'UNE categorie
                « bas » et plusieurs « haut » : le clip du bas est deja
                monte (le match, puis la demo) et le haut doit changer a SA
                coupe, pas a une duree fixe ;
      `etapes`  sur chaque clip de la DERNIERE categorie « bas » : l'instant
                ou l'ecran de chaque etape apparait.
    Claude SITUE chaque instant, la mesure le PRECISE (ia.reperer : le son
    pour l'ancre et le depart, la coupe franche pour les coupes). Une coupe
    que la mesure ne confirme pas n'est PAS posee : a cet endroit, 0,3 s
    d'erreur se voit plus qu'une duree fixe. Les moments : ceux donnes,
    sinon ceux lus dans l'exemple (`ia.calage`), sinon les plus courants.
    `neufs` = seulement ce qui manque (le passage automatique) ; a la
    demande, tout est refait. Certitude sous 0,5 : rien.
    -> [{"clip", "partie", "quoi", "dit"}]."""
    c = load_serie(cid)
    if not c or not c["settings"].get("split") or c.get("prise"):
        return []
    _plans, hauts, _bas, ets = remixer.split_slots(c)
    bas = remixer.bas_slots(c)
    if not hauts or not bas:
        return []
    lu = (c.get("ia") or {}).get("calage") or {}
    mb = (moment_bas if moment_bas is not None else lu.get("moment_bas") or CALAGE_BAS).strip()
    mh = (moment_haut if moment_haut is not None else lu.get("moment_haut") or CALAGE_HAUT).strip()
    rdv = bool(mb and mh)
    if etapes is None:
        etapes = True
    # Un seul clip en bas pour plusieurs rails en haut : il porte sa coupe.
    coupe = len(bas) == 1 and len(hauts) == 2
    textes = [str((e.get("captions") or [""])[0] or e.get("name") or "").replace("|", " ")
              for e in ets]
    base = SERIES_DIR / cid

    def manque(sl, nom, cles):
        m = (sl.get("sync") or {}).get(nom) or {}
        return [k for k in cles if m.get(k) is None]

    demandes = []           # (categorie, [cles], fiche)

    def ajoute(sl, cles, questions, mesures):
        for f in remixer.slot_clips_all(base, sl):
            nom = os.path.basename(str(f))
            if neufs and not manque(sl, nom, cles):
                continue
            d = remixer.probe(f)[0] or 0.0
            if d < 1.0:
                continue
            q = (f"UN instant : {questions[0]}" if len(cles) == 1 else
                 f"{len(cles)} instants, dans cet ordre : "
                 + " ; ".join(f"{n}. {x}" for n, x in enumerate(questions, 1)))
            demandes.append((sl, list(cles), {"nom": nom, "chemin": str(f), "duree": d,
                                              "question": q, "precis": True,
                                              "mesures": list(mesures)}))
    if rdv and coupe:
        ajoute(bas[0], ("ancre", "coupes"), (mb, CALAGE_COUPE), ("attaque", "coupe"))
    elif rdv:
        ajoute(bas[0], ("ancre",), (mb,), ("attaque",))
    elif coupe:
        ajoute(bas[0], ("coupes",), (CALAGE_COUPE,), ("coupe",))
    if rdv:
        ajoute(hauts[0], ("depart",), (mh,), ("attaque",))
    f1 = lambda v: f"{v:.2f}".rstrip("0").rstrip(".").replace(".", ",")
    faits = []

    def passe(lot):
        if not lot:
            return
        res = ia.reperer([x[2] for x in lot], progres)
        for sl, cles, k in lot:
            r = res.get(k["nom"])
            if not r or not r["instants"] or r["sur"] < 0.5:
                continue
            marques = sl.setdefault("sync", {}).setdefault(k["nom"], {})
            if cles == ["etapes"]:
                inst = [round(max(0.0, min(float(x), k["duree"])), 2) for x in r["instants"]]
                if len(inst) != len(textes) or any(b < a for a, b in zip(inst, inst[1:])):
                    continue                      # pas une liste d'etapes : rien
                marques["etapes"] = inst
                faits.append({"clip": k["nom"], "partie": sl["name"], "quoi": "etapes",
                              "dit": "étapes à " + " · ".join(f1(x) for x in inst) + " s"})
                continue
            if len(r["instants"]) < len(cles):
                continue
            mes = r.get("mesure") or [""] * len(cles)
            for n, cle in enumerate(cles):
                t = round(max(0.0, min(float(r["instants"][n]), k["duree"])), 2)
                sur = mes[n] if n < len(mes) else ""
                if cle == "coupes":
                    if sur != "coupe" or not 0.3 < t < k["duree"] - 0.3:
                        continue                  # pas confirmee par la mesure
                    marques["coupes"] = [t]
                    dit = f"le bas change de sujet à {f1(t)} s (coupe mesurée)"
                else:
                    marques[cle] = t
                    dit = (("rendez-vous à " if cle == "ancre" else "la réaction part à ")
                           + f1(t) + " s" + {"son": " (lu dans le son)",
                                             "mouvement": " (lu dans le mouvement)"}.get(sur, ""))
                faits.append({"clip": k["nom"], "partie": sl["name"], "quoi": cle, "dit": dit})

    passe(demandes[:CALAGE_MAX])
    # LES ETAPES, EN SECOND : elles ont besoin de savoir OU elles commencent.
    # Sur un clip du bas deja monte (le match, puis la demo), la premiere
    # etape est a la COUPE, pas a 0 — sans le dire, Claude comptait le match
    # comme l'etape 1 et toutes les suivantes tombaient un cran trop tot
    # (mesure le 23/11). Un ecran qui change est une coupe franche : chaque
    # instant est recale sur la mesure la plus proche.
    if etapes and len(textes) >= 2:
        lot = []
        for f in remixer.slot_clips_all(base, bas[-1]):
            nom = os.path.basename(str(f))
            d = remixer.probe(f)[0] or 0.0
            if d < 1.0 or (neufs and not manque(bas[-1], nom, ("etapes",))):
                continue
            cps = ((bas[-1].get("sync") or {}).get(nom) or {}).get("coupes") or []
            t0 = float(cps[-1]) if cps else 0.0
            lot.append((bas[-1], ["etapes"], {
                "nom": nom, "chemin": str(f), "duree": d, "precis": False,
                "mesures": ["ecran"] * len(textes), "images_max": 60,
                "question": f"{len(textes)} instants, un par étape, dans cet ordre : "
                + " ; ".join(f"{n}. « {t} »" for n, t in enumerate(textes, 1))
                + (f". ATTENTION : ces étapes ne commencent qu'à {t0:.2f} s (avant, la vidéo "
                   f"montre autre chose) — la première est donc à {t0:.2f} s."
                   if t0 else ". La première commence au début du clip (0).")}))
        passe(lot[:CALAGE_MAX])
    if faits:
        save_serie(c)
    return faits


# ------------------------------------------------------------------
# LES BONS MOMENTS D'UN CLIP (23/11) — voir ia.CONSIGNES_MOMENTS
# ------------------------------------------------------------------
MOMENTS_MAX = 24            # clips regardes par passage (trois de front)


def ia_moments(cid, progres=None, noms=None, slot_id=None, clip=None,
               consigne="", neufs=False, coupe_debut=None, coupe_fin=None,
               entier=False):
    """Pose la PARTIE UTILE des clips (`par_clip[nom]` : debut, fin).
    Trois facons : `entier` (on reprend tout), des secondes donnees
    (`coupe_debut` / `coupe_fin`, sans Claude), ou Claude qui REGARDE la
    pellicule de chaque clip (avec la `consigne` de la personne s'il y en a
    une). `noms` / `slot_id` / `clip` disent lesquels ; `neufs` = seulement
    ceux qu'on n'a jamais regardes et qui n'ont pas deja leur decoupe.
    Ni le clip du BAS d'un split (il passe en entier, c'est la regle) ni
    une serie « on the spot » (ses reprises ont leur propre ecoute).
    -> [{"clip", "partie", "debut", "fin", "duree", "raison"}], ce qui a
    change seulement."""
    c = load_serie(cid)
    if not c:
        raise ValueError("Série introuvable")
    if c.get("prise"):
        return []
    vus = set(c.get("moments_vus") or [])
    # LE DETECTEUR A CHANGE (24/11) : ce que l'ancien a regarde est regarde
    # de nouveau, une fois. La liste est gardee sur la serie parce qu'un
    # passage ne prend que MOMENTS_MAX clips : le reste attend le suivant.
    if int(c.get("moments_v") or 1) < ia.MOMENTS_VERSION:
        c["moments_revoir"] = sorted(vus)
        c["moments_v"] = ia.MOMENTS_VERSION
        save_serie(c)
    revoir = set(c.get("moments_revoir") or [])
    presents = set()
    cibles = []
    for sl in c["slots"]:
        if (sl.get("off") or sl.get("incrust")
                or sl.get("split_role") in ("etape", "bas")):
            continue
        if slot_id and sl["id"] != slot_id:
            continue
        for f in remixer.slot_clips_all(SERIES_DIR / cid, sl):
            nom = os.path.basename(str(f))
            presents.add(nom)
            if (noms is not None and nom not in noms) or (clip and nom != clip):
                continue
            regl = (sl.get("par_clip") or {}).get(nom) or {}
            if neufs and nom not in revoir and (
                    nom in vus or regl.get("debut") or regl.get("fin")):
                continue
            # Une coupe posee A LA MAIN (outil de coupe) n'est jamais revue
            # par le passage automatique, meme apres un changement de
            # detecteur : la personne a choisi son image.
            if neufs and regl.get("main"):
                revoir.discard(nom)
                continue
            cibles.append((str(f), nom, sl))
    cibles = cibles[:MOMENTS_MAX]
    if not slot_id and revoir - presents:
        # Un clip retire depuis n'a plus a etre revu.
        revoir &= presents
    if not cibles:
        if sorted(revoir) != sorted(c.get("moments_revoir") or []):
            c["moments_revoir"] = sorted(revoir)
            if not revoir:
                c.pop("moments_revoir", None)
            save_serie(c)
        return []
    choix = {}
    if entier:
        choix = {nom: (0.0, 0.0, "") for _f, nom, _s in cibles}
    elif coupe_debut is not None or coupe_fin is not None:
        for f, nom, _sl in cibles:
            d = remixer.probe(f)[0] or 0.0
            a = max(0.0, _nombre(coupe_debut))
            b = d - max(0.0, _nombre(coupe_fin))
            if b - a >= 0.5:
                choix[nom] = (a, b, "")
    else:
        if not ia.disponible()[0]:
            return []
        fiches = []
        for f, nom, sl in cibles:
            d = remixer.probe(f)[0] or 0.0
            mots = [m for m in (transcription.en_cache(f) or []) if len(m) >= 3]
            fiches.append({
                "nom": nom, "duree": d, "partie": sl["name"],
                "attendu": sl.get("consigne", ""),
                "dit": (f"de {float(mots[0][1]):.1f} s à {float(mots[-1][2]):.1f} s : « "
                        + " ".join(str(m[0]) for m in mots) + " »") if mots else "",
                "images": ia.pellicule(f, d)})
        res = ia.bons_moments(fiches, consigne, progres)
        for f, nom, _sl in cibles:
            r = res.get(nom)
            # Une certitude basse = on ne coupe pas : un clip pris en entier
            # est moyen, un clip mal coupe est rate.
            if r and (r["sur"] >= 0.5 or consigne):
                choix[nom] = (r["debut"], r["fin"], r["raison"])
            if r:
                # Une question restee sans reponse (panne, delai) n'est pas
                # un clip regarde : il le sera au prochain passage.
                vus.add(nom)
                revoir.discard(nom)
    faits = []
    for f, nom, sl in cibles:
        if nom not in choix:
            continue
        d = remixer.probe(f)[0] or 0.0
        a, b, raison = choix[nom]
        a = max(0.0, min(float(a), d))
        b = d if not b else max(0.0, min(float(b), d))
        if b - a < 0.5:                         # reponse absurde : on garde tout
            a, b = 0.0, d
        if not consigne and not entier and coupe_debut is None and coupe_fin is None:
            a0, b0 = a, b
            a, b = moments_garde_fous(cid, c, sl, f, a, b, d)
            # Ce que le garde-fou a du rajouter se DIT (`serie_obstacles`).
            notes = c.setdefault("moments_notes", {})
            if a < a0 - 0.2 or b > b0 + 0.2:
                notes[nom] = (f"le bon passage ne fait que {_sec(b0 - a0)} (de {_sec(a0)} à {_sec(b0)}) "
                              f"et sa place en demande plus : je garde de {_sec(a)} à {_sec(b)}, "
                              f"donc un peu de l'installation ou de la fin.")
            else:
                notes.pop(nom, None)
            if not notes:
                c.pop("moments_notes", None)
        elif nom in (c.get("moments_notes") or {}):
            c["moments_notes"].pop(nom, None)
        regl = dict((sl.get("par_clip") or {}).get(nom) or {})
        avant = (round(float(regl.get("debut") or 0), 2), round(float(regl.get("fin") or 0), 2))
        # `main` = une coupe choisie par la personne (outil de coupe, ou un
        # chiffre dicte au Monteur) ; ce que Claude choisit ne l'est pas.
        regl.pop("main", None)
        if coupe_debut is not None or coupe_fin is not None:
            regl["main"] = 1
        # Moins d'un quart de seconde a enlever (le pas de la pellicule) :
        # ce n'est pas une coupe, c'est du bruit.
        if a >= 0.2:
            regl["debut"] = round(a, 2)
        else:
            regl.pop("debut", None)
        if d - b >= 0.3:
            regl["fin"] = round(b, 2)
        else:
            regl.pop("fin", None)
        apres = (round(float(regl.get("debut") or 0), 2), round(float(regl.get("fin") or 0), 2))
        if not (regl.get("debut") or regl.get("fin")):
            regl.pop("main", None)
        if apres == avant:
            continue
        pc = sl.setdefault("par_clip", {})
        if regl:
            pc[nom] = regl
        else:
            pc.pop(nom, None)
        if not pc:
            sl.pop("par_clip", None)
        faits.append({"clip": nom, "partie": sl["name"], "duree": round(d, 2),
                      "debut": apres[0], "fin": apres[1] or round(d, 2), "raison": raison})
    c["moments_vus"] = sorted(vus)[-400:]
    if revoir:
        c["moments_revoir"] = sorted(revoir)
    else:
        c.pop("moments_revoir", None)
    save_serie(c)
    return faits


def moments_besoin(cid, c, sl):
    """Combien de secondes la partie utile d'un clip de cette categorie
    doit AU MOINS garder, 0 si rien ne l'impose. Un rail du haut : son
    relais ; le DERNIER rail d'un split, qui va jusqu'au bout : ce qu'il
    reste du bas apres les relais d'avant. Une catégorie plein cadre : sa
    duree."""
    if sl.get("split_role") != "haut":
        return 0.0 if sl.get("complet") else float(sl.get("dur_max") or 0)
    r = float(sl.get("relais") or 0)
    if r:
        return r
    hauts = [x for x in c["slots"] if x.get("split_role") == "haut" and not x.get("off")]
    if not hauts or hauts[-1] is not sl:
        return 0.0
    bas = 0.0
    for x in c["slots"]:
        if x.get("split_role") == "bas" and not x.get("off"):
            ds = [remixer.bas_vu(x, str(f))[2] or 0.0
                  for f in remixer.slot_clips_all(SERIES_DIR / cid, x)]
            bas += max(ds) if ds else 0.0
    avant = sum(float(x.get("relais") or 0) for x in hauts[:-1])
    return max(0.0, round(bas - avant, 2))


def moments_garde_fous(cid, c, sl, f, a, b, d):
    """Ce que Claude a choisi, borne par ce qui se SAIT. (1) Le rendez-vous
    note sur le clip (`depart`) reste dedans, avec de la montee avant et la
    reaction apres. (2) La partie garde la longueur dont le montage a
    besoin, quand le clip l'a : d'abord en rallongeant la FIN (dans le
    doute, on la garde), ensuite seulement en reprenant du debut. Sur les 14
    clips de Fairside, c'est ce qui rattrape le seul rate du detecteur : une
    fin posee a 3,5 s, avant la reaction."""
    dep = remixer.repere(sl, f, "depart")
    if dep is not None:
        dep = float(dep)
        a = min(a, max(0.0, dep - remixer.AVANCE_MINI))
        b = max(b, min(d, dep + 2.0))
    # (3) Dans une serie PARLEE, aucun mot n'est coupe : le detecteur coupe
    # volontiers un debut « pas encore dans le jeu », et quelqu'un qui parle
    # des la premiere image a l'air neutre sur une photo. Pas pour un clip
    # qui garde seulement son SON (une reaction) : ce qui s'y dit pendant
    # l'installation (« ok, go ») est justement a enlever.
    if (c.get("settings") or {}).get("parle"):
        mots = [m for m in (transcription.en_cache(f) or []) if len(m) >= 3]
        if mots:
            a = min(a, max(0.0, float(mots[0][1]) - 0.15))
            b = max(b, min(d, float(mots[-1][2]) + 0.2))
    besoin = min(moments_besoin(cid, c, sl), d)
    if besoin and b - a < besoin:
        b = min(d, a + besoin)
        if b - a < besoin:
            a = max(0.0, b - besoin)
    return a, b


# ------------------------------------------------------------------
# CE QUI OBLIGE LE MONTEUR A MAL FAIRE (24/11)
# ------------------------------------------------------------------
# « Si jamais il y a telle affaire qui est mal faite a cause de ca, faut que
# dans Precisions pour le monteur il m'ecrive : il y a telle affaire qui
# fait que je suis oblige de faire ca. » Le moteur fait des COMPROMIS sans
# rien dire : un clip trop court pour sa place et il commence avant que la
# personne soit en place, ou la moitie haute finit au noir ; une reaction
# qui arrive trop tot dans son clip et l'installation se voit. Tout ca se
# CALCULE — c'est `split_fenetres` qui decide, on lui redemande — donc
# c'est l'app qui l'ecrit, pas Claude : gratuit, instantane, et jamais
# invente. Chaque ligne dit ce qui est mal fait, POURQUOI, et quoi filmer
# pour que ca n'arrive plus.
OBSTACLES_MAX = 12


def _sec(v):
    return f"{v:.1f}".replace(".", ",") + " s"


def serie_obstacles(cid, c, per_slot=None):
    """[texte] : les compromis que le montage de cette serie va faire.
    `per_slot` = {id de categorie: [chemins]} si l'appelant l'a deja."""
    d = SERIES_DIR / cid
    if c.get("prise"):
        return []
    clips = lambda sl: [str(f) for f in (per_slot[sl["id"]] if per_slot and sl["id"] in per_slot
                                         else remixer.slot_clips_all(d, sl))
                        if os.path.basename(str(f)) not in remixer.slot_hidden(sl)]
    nom = lambda sl: re.sub(r"^\d+-", "", sl.get("name") or "")
    out = []
    # (Fonctionnalité ajoutée : un plan repris de l'exemple n'a pas de clip
    # a deposer — ce n'est pas un obstacle.)
    actifs = [sl for sl in c["slots"] if not sl.get("off") and not sl.get("incrust")
              and not sl.get("exemple_src")]
    split = bool((c.get("settings") or {}).get("split"))
    for sl in actifs:
        if sl.get("split_role") == "etape" or (not split and int(sl.get("min") or 1) <= 0):
            continue
        if not clips(sl):
            out.append(f"La partie « {nom(sl)} » n'a aucun clip : je ne peux rien monter tant qu'elle est vide.")
    notes = c.get("moments_notes") or {}
    if not split:
        for sl in actifs:
            besoin = 0.0 if sl.get("complet") else float(sl.get("dur_min") or sl.get("dur_max") or 0)
            for f in clips(sl):
                n = os.path.basename(f)
                a, b, _dd = remixer.plage_utile(f, sl)
                if besoin and b - a < besoin - 0.15:
                    out.append(f"« {n} » ({nom(sl)}) : il n'a que {_sec(b - a)} de bon pour une partie de "
                               f"{_sec(besoin)}. Je le prends en entier et la vidéo sort plus courte. "
                               f"Il faudrait un clip d'au moins {_sec(besoin + 1.5)}.")
                elif n in notes:
                    out.append(f"« {n} » ({nom(sl)}) : {notes[n]}")
        return out[:OBSTACLES_MAX]

    hauts = [sl for sl in actifs if sl.get("split_role") == "haut"]
    bas = [sl for sl in actifs if sl.get("split_role") == "bas"]
    if len(bas) != 1 or not hauts:
        return out[:OBSTACLES_MAX]          # plusieurs bas enchaines : pas calcule
    cb = clips(bas[0])[:20]
    ch = [clips(sl) for sl in hauts]
    if not cb or any(not x for x in ch):
        return out[:OBSTACLES_MAX]
    pire = {}                               # (k, clip) -> le pire cas sur tous les clips du bas
    for src_b in cb:
        bas_b, _entree, duree = remixer.bas_vu(bas[0], src_b)
        duree = duree or 0.0
        if duree <= 0:
            continue
        for k, sl in enumerate(hauts):
            for src in ch[k]:
                essai = [(h, (src if j == k else ch[j][0])) for j, h in enumerate(hauts)]
                try:
                    rails, tete, ancre_t = remixer.split_fenetres(essai, src_b, bas_b, duree)
                except Exception:                               # noqa: BLE001
                    continue
                r = next((x for x in rails if x[0] is sl), None)
                if not r:
                    continue
                _sl, _src, t0, fin, seek = r
                ua, ub, dsrc = remixer.plage_utile(src, sl)
                place = fin - t0
                m = pire.setdefault((k, src), {"avant": 0.0, "noir": 0.0, "apres": 0.0,
                                               "place": 0.0, "montee": None})
                m["place"] = max(m["place"], place)
                m["avant"] = max(m["avant"], ua - seek)
                m["noir"] = max(m["noir"], seek + place - dsrc)
                m["apres"] = max(m["apres"], seek + place - ub)
                if k == 0 and ancre_t is not None and remixer.repere(sl, src, "depart") is not None:
                    m["montee"] = ancre_t if m["montee"] is None else min(m["montee"], ancre_t)
    for (k, src), m in pire.items():
        sl = hauts[k]
        n = os.path.basename(src)
        ua, ub, dsrc = remixer.plage_utile(src, sl)
        dep = remixer.repere(sl, src, "depart")
        tete = f"« {n} » ({nom(sl)}) : "
        if m["noir"] > 0.15:
            out.append(tete + f"il dure {_sec(dsrc)} et sa place en demande {_sec(m['place'])} : "
                       f"la moitié du haut passe au noir pendant {_sec(m['noir'])} à la fin. "
                       f"Il faudrait un clip d'au moins {_sec(m['place'] + ua + 1.0)}.")
        elif m["avant"] > 0.15 and k == 0 and dep is not None:
            out.append(tete + f"ta réaction part à {_sec(float(dep))} et tu n'es dans le jeu qu'à {_sec(ua)}. "
                       f"Pour garder un peu de montée avant le moment fort, je suis obligé de montrer "
                       f"{_sec(m['avant'])} où tu t'installes encore. Refilme en laissant 2 à 3 s de jeu "
                       f"avant de réagir.")
        elif m["avant"] > 0.15:
            out.append(tete + f"il dure {_sec(dsrc)} et tu n'es en place qu'à {_sec(ua)}, mais sa place "
                       f"demande {_sec(m['place'])} : je suis obligé de commencer {_sec(m['avant'])} avant, "
                       f"pendant l'installation. Il faudrait un clip d'au moins {_sec(m['place'] + ua + 1.0)}.")
        elif m["apres"] > 0.3:
            out.append(tete + f"le bon passage finit à {_sec(ub)} mais sa place demande {_sec(m['place'])} : "
                       f"on voit {_sec(m['apres'])} de la fin, quand tu sors du jeu. Continue de jouer "
                       f"plus longtemps avant d'arrêter la caméra.")
        elif m["montee"] is not None and m["montee"] < min(remixer.AVANCE_MINI, 1.45) - 0.05:
            out.append(tete + f"ta réaction arrive {_sec(m['montee'])} après le début du bon passage : "
                       f"la vidéo s'ouvre presque sur le moment fort, sans montée. Laisse 2 à 3 s "
                       f"de jeu avant de réagir.")
        elif n in notes:
            out.append(tete + notes[n])
    return out[:OBSTACLES_MAX]


def moments_dit(x):
    """« 1,5 → 7,0 s sur 8,7 » pour un rapport."""
    f = lambda v: f"{v:.1f}".replace(".", ",")
    return f"{f(x['debut'])} → {f(x['fin'])} s gardées sur {f(x['duree'])}"


def qualite_serie(cid):
    """{nom du clip: [avertissements]} pour les clips DEJA mesures, et
    combien restent a mesurer — mesures lancees en fond, l'ecran repasse."""
    c = load_serie(cid)
    if not c:
        return None
    out, a_faire = {}, []
    for s in c["slots"]:
        if s.get("split_role") == "etape":
            continue
        for f in remixer.slot_clips_all(SERIES_DIR / cid, s):
            try:
                cle = qualite._cle(str(f))
            except OSError:
                continue
            m = qualite._charger().get(cle)
            if m is None and cle not in qualite._charger():
                a_faire.append(str(f))
                continue
            av = qualite.avertissements(m, float(s.get("dur_max") or 0),
                                        bool(s.get("son")))
            r = (c.get("remarques") or {}).get(Path(f).name)
            if r:
                av.append(r)
            if av:
                out[Path(f).name] = av
    if a_faire:
        _qualite_en_fond(a_faire)
    return {"clips": out, "reste": len(a_faire)}


_QUALITE_EN_COURS = set()


def _qualite_en_fond(chemins):
    neufs = [x for x in chemins if x not in _QUALITE_EN_COURS]
    if not neufs:
        return
    _QUALITE_EN_COURS.update(neufs)

    def fil():
        for x in neufs:
            try:
                qualite.mesure_en_cache(x)
            finally:
                _QUALITE_EN_COURS.discard(x)
    threading.Thread(target=fil, daemon=True).start()


def ia_etape(camp_id=None, serie_id=None):
    """LA prochaine chose a faire, calculee sans IA: l'etat de l'app le
    dit deja, et une reponse instantanee et gratuite vaut mieux qu'une
    devinette. L'assistant la recoit aussi, pour ne pas inventer."""
    c = load_serie(serie_id) if serie_id else None
    if c and not camp_id:
        camp_id = c.get("campaign_id")
    camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
    if not camp and not c:
        if not plateau.campaigns():
            return "Clique « Nouvelle campagne » à gauche, puis « Avec l'IA » : colle le brief et dépose la vidéo exemple."
        return "Ouvre une campagne à gauche, ou clique « Nouvelle campagne »."
    if not c:
        ses = [x for x in list_series() if str(x.get("campaign_id") or "") == str(camp["id"])]
        if not ses:
            return f"« {camp['name']} » n'a pas encore de série. Crée-la avec « + Série », ou refais la campagne « Avec l'IA »."
        c = load_serie(ses[0]["id"])
        serie_id = c["id"]
    vd = vrac_dir(serie_id)
    if vd.is_dir() and remixer.list_media(str(vd), remixer.VIDEO_EXTS):
        return (f"Des clips attendent dans « {c['name']} » (en haut de l'onglet « Clips ») : "
                f"« Trier », ou choisis leur catégorie à la main.")
    cats = [s for s in c["slots"] if not s.get("off") and s.get("split_role") != "etape"]
    vides = [s for s in cats if not remixer.slot_clips(SERIES_DIR / serie_id, s)]
    if vides:
        s = vides[0]
        quoi = f" — {s['consigne']}" if s.get("consigne") else ""
        return (f"Filme les clips de « {s['name']} »{quoi}. Puis « Déposer tous les clips » "
                f"dans la série « {c['name']} ».")
    maigres = [s for s in cats if len(remixer.slot_clips(SERIES_DIR / serie_id, s)) < 3]
    od = Path(remixer.output_dir(SERIES_DIR / serie_id, c))
    sorties = list(od.glob("*.mp4")) if od.exists() else []
    if not sorties and not plateau.generated_total(serie_id):
        return f"Génère une vidéo pour vérifier le montage : série « {c['name']} », onglet « Générer »."
    if maigres:
        s = maigres[0]
        return (f"Ajoute des prises à « {s['name']} » : avec moins de 3 clips, les vidéos "
                f"se ressemblent trop.")
    if not int(c.get("auto_jour") or 0):
        return f"Branche l'envoi automatique : série « {c['name']} », onglet « Publier »."
    return f"Tout roule : « {c['name']} » envoie {c['auto_jour']} vidéo(s) par jour sur Buffer."


def ia_contexte(camp_id=None, serie_id=None):
    """Ce que l'assistant sait de l'etat, en texte. Court: c'est renvoye a
    chaque question."""
    L = [f"Aujourd'hui : {time.strftime('%Y-%m-%d %H:%M')}"]
    camps = plateau.campaigns()
    L.append("Campagnes : " + (", ".join(x["name"] for x in camps) or "aucune"))
    c = load_serie(serie_id) if serie_id else None
    if c and not camp_id:
        camp_id = c.get("campaign_id")
    camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
    if camp:
        L.append(f"\nCAMPAGNE OUVERTE : « {camp['name']} » — objectif {plateau.target_of(camp) or '?'} "
                 f"vidéo(s)/jour, postées aujourd'hui {plateau.posted_today(camp['id'])}.")
        if camp.get("notes"):
            L.append("Notes : " + camp["notes"][:800])
        try:
            b = json.loads(camp.get("brief_json") or "{}")
            if b.get("brut"):
                L.append("Brief (début) : " + brief_en_texte(b, " / ")[:1500])
        except ValueError:
            pass
        ses = [x for x in list_series() if str(x.get("campaign_id") or "") == str(camp["id"])]
        L.append("Séries : " + (", ".join(x["name"] for x in ses) or "aucune"))
        if not c and ses:
            c = load_serie(ses[0]["id"])
    if c:
        sid = c["id"]
        L.append(f"\nSÉRIE OUVERTE : « {c['name']} » "
                 f"({'split screen' if c['settings'].get('split') else 'plein cadre'})"
                 f", envoi auto {int(c.get('auto_jour') or 0)}/jour.")
        for s in c["slots"]:
            if s.get("split_role") == "etape":
                L.append(f"- étape (texte dans la bande) : {(s.get('captions') or [''])[0]}")
                continue
            n = len(remixer.slot_clips(SERIES_DIR / sid, s))
            L.append(f"- catégorie « {s['name']} » : {n} clip(s)"
                     + (" (mise de côté)" if s.get("off") else "")
                     + (f" — à filmer : {s['consigne']}" if s.get("consigne") else "")
                     + (f" — script : {s['script']}" if s.get("script") else ""))
        vd = vrac_dir(sid)
        nv = len(remixer.list_media(str(vd), remixer.VIDEO_EXTS)) if vd.is_dir() else 0
        if nv:
            L.append(f"{nv} clip(s) déposé(s), pas encore triés.")
        L.append(f"Vidéos générées en tout : {plateau.generated_total(sid)}.")
        if (c.get("ia") or {}).get("questions"):
            L.append("Questions ouvertes pour le client : " + " / ".join(c["ia"]["questions"]))
    L.append("\nPROCHAINE ÉTAPE (calculée par l'app) : " + ia_etape(camp_id, serie_id))
    return "\n".join(L)




# ------------------------------------------------------------------
# Le monteur et le chef de campagne
# ------------------------------------------------------------------
# On PARLE a l'IA (« raccourcis l'accroche », « 5 par jour sur lovable »).
# Claude rend des actions; `ia_traduire` les change en requetes sur les
# routes de l'interface — les memes gardes, rien de neuf qui ecrive — et
# l'utilisateur les applique d'un clic. Avant d'appliquer, l'interface
# prend une PHOTO de ce qui va bouger (serie.json tel quel, colonnes de la
# campagne): « Annuler » la remet, sans avoir a calculer l'inverse de
# chaque action.
IA_PHOTOS = {}
IA_PHOTOS_MAX = 30
# Ce que l'IA peut changer sur une campagne. Ni identifiants ni mots de
# passe: un chef de campagne n'a aucune raison de les reecrire.
IA_CAMP_COLS = ("name", "daily_target", "pay_per_video", "pay_cycle",
                "pay_anchor", "notes", "paused", "statut",
                # Brancher Buffer peut poser le pseudo Instagram — un nom
                # public, pas un identifiant — et, avec lui, le depart du warmup.
                "ig_handle", "ig_warm_at")


def ia_buffer_etat(camp, c):
    """Ce que le Monteur doit savoir pour BRANCHER BUFFER (23/11, « faut
    qu'on puisse dire au monteur de connecter Buffer pour cette campagne ») :
    la cle est-elle la, quels comptes Buffer connait, lequel est celui de la
    campagne, sur quoi la serie publie, et ce qui bloque. La liste des
    comptes vient du cache de six heures (`canaux_buffer`) : aucun appel de
    plus a chaque message. Jamais la cle elle-meme."""
    L = []
    etat = publisher.status()
    cle = etat["buffer"]
    # Publier demande DEUX branchements : la cle Buffer, et le stockage
    # Cloudflare R2 (Buffer veut une adresse publique pour lire la video).
    # Le Monteur dit lequel manque et GUIDE (ia.GUIDE_PUBLIER) — il ne
    # saisit jamais une cle lui-meme.
    r2 = ("stockage Cloudflare R2 : configuré" if etat["r2"] else
          "stockage Cloudflare R2 : MANQUE (les cinq valeurs de l'onglet Publier)")
    if not cle:
        return ("\nPUBLICATION : clé Buffer : MANQUE ; " + r2 + ". Rien ne peut être branché "
                "tant que la clé Buffer n'est pas collée dans l'onglet Publier : GUIDE-le.")
    chans = canaux_buffer()
    noms = [_pseudo(x.get("name")) for x in chans]
    L.append("\nPUBLICATION : clé Buffer : branchée ; " + r2 + ". Comptes connectés dans Buffer : "
             + (", ".join("@" + n for n in noms) if noms else
                "AUCUN" + (f" ({_CANAUX.get('erreur')})" if _CANAUX.get("erreur") else
                           " (il faut d'abord connecter l'Instagram sur buffer.com)")))
    if camp:
        h = _pseudo(camp.get("ig_handle"))
        L.append(f"Campagne « {camp['name']} » : Instagram "
                 + (f"@{h} — " + ("CONNECTÉ à Buffer" if h in noms else "PAS dans Buffer")
                    if h else "aucun pseudo noté — pas branchée"))
    if c:
        cs = comptes_serie(c["id"], c)
        L.append(f"Série « {c['name']} » publie sur : "
                 + (", ".join("@" + _pseudo(x.get("name")) for x in cs) if cs else "AUCUN compte")
                 + f" ; envoi auto {int(c.get('auto_jour') or 0)}/jour ; "
                 + f"{len([d for d in c.get('descriptions', []) if d.strip()])} légende(s) du post"
                 + (f" ; BLOQUÉ : {auto_bloquant(c['id'], c)}" if auto_bloquant(c["id"], c) else ""))
    return "\n".join(L)


def _norme(t):
    return re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKD", str(t or "").lower())
                  .encode("ascii", "ignore").decode())


def _series_noms():
    """[(id, nom, campaign_id)] sans compter les clips: list_series() le
    fait pour chaque serie, et on n'a besoin que des noms."""
    out = []
    if SERIES_DIR.exists():
        for d in sorted(SERIES_DIR.iterdir()):
            try:
                j = json.loads((d / "serie.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append((d.name, j.get("name") or d.name, j.get("campaign_id")))
    return out


def _trouver(nom, choix, cle):
    """Le meilleur element de `choix` pour `nom`: egalite sans casse ni
    accents, puis inclusion. None si rien ou si l'inclusion est ambigue."""
    n = _norme(nom)
    if not n:
        return None
    egaux = [x for x in choix if _norme(cle(x)) == n]
    if egaux:
        return egaux[0]
    dedans = [x for x in choix if n in _norme(cle(x)) or _norme(cle(x)) in n]
    return dedans[0] if len(dedans) == 1 else None


def _s(v):
    return f"{float(v):.1f}".replace(".", ",")


def _duree_txt(sl):
    a, b = float(sl.get("dur_min") or 0), float(sl.get("dur_max") or 0)
    if sl.get("complet"):
        return "clip entier"
    if not b:
        return "auto"
    return f"{_s(a)} s" if abs(a - b) < 0.01 else f"{_s(a)}–{_s(b)} s"


def ia_contexte_detail(camp_id=None, serie_id=None):
    """L'etat complet de ce qui est ouvert, pour le monteur: les noms
    EXACTS, les durees, les textes, les reglages. Le contexte court de
    l'assistant ne suffit pas a viser une categorie sans se tromper."""
    L = [ia_contexte(camp_id, serie_id)]
    c = load_serie(serie_id) if serie_id else None
    if c and not camp_id:
        camp_id = c.get("campaign_id")
    camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
    noms = _series_noms()
    camps = {str(x["id"]): x["name"] for x in plateau.campaigns()}
    L.append("\nTOUTES LES SÉRIES : " + "; ".join(
        f"« {n} »" + (f" (campagne {camps[str(k)]})" if str(k) in camps else "")
        for _, n, k in noms))
    if camp:
        pay = plateau.next_payment(camp)
        L.append(f"\nCAMPAGNE « {camp['name']} » EN DÉTAIL : "
                 f"{'EN PAUSE' if camp.get('paused') else 'active'}, "
                 f"objectif_jour {camp.get('daily_target') or '—'}, "
                 f"paie_video {camp.get('pay_per_video') or '—'}, "
                 f"cycle_paie {camp.get('pay_cycle') or '—'}, "
                 f"date_paie {camp.get('pay_anchor') or '—'}"
                 + (f", prochain paiement le {pay['date']} : {pay['montant']} "
                    f"({pay['videos']} vidéos)" if pay else ""))
        if camp.get("notes"):
            L.append("Notes complètes : " + camp["notes"][:2000])
        if not c:
            ses = [i for i, _, k in noms if str(k or "") == str(camp["id"])]
            c = load_serie(ses[0]) if ses else None
    if c:
        st = c["settings"]
        L.append(f"\nSÉRIE « {c['name']} » EN DÉTAIL : taille_texte {st.get('caption_size')}, "
                 f"style_texte {st.get('caption_style')}, melanger_ordre "
                 f"{bool(st.get('shuffle_slots'))}, musique_volume "
                 f"{st.get('music_volume_max')}, sans_musique {bool(st.get('mute'))}, "
                 f"envoi_auto_jour {int(c.get('auto_jour') or 0)}"
                 + (f" (demain {c['auto_demain']['n']})" if c.get("auto_demain") else "")
                 + f", format {'SPLIT SCREEN' if st.get('split') else 'plein cadre'}"
                 + f", parle {bool(st.get('parle'))}"
                 + (", sous_titres_caches True" if st.get("subtitle_cache") else "")
                 + (", sans_son True (vidéo muette)" if st.get("sans_son") else "")
                 + f", images_auto {bool(int(st.get('images_auto', 1) or 0))}"
                 # Fonctionnalité ajoutée : animation des sous-titres.
                 + (f", anim_sous_titres {st.get('subtitle_anim') or '(aucune)'}" if st.get("parle") else "")
                 # Fonctionnalité ajoutée : place et taille de chaque image.
                 + (", images par mot : " + ", ".join(
                        r.get("mot", "") + f" (place {r.get('place') or 'tete'}"
                        + (f", taille {r['taille']}" if r.get("taille") else ", taille auto") + ")"
                        for r in c["images_regles"])
                    if c.get("images_regles") else ""))
        if choix_liste(c):
            L.append("CHOIX DE LA PERSONNE (demandés par elle, gardés pour TOUTES les vidéos même "
                     "quand la vidéo exemple change ; ne les change que si elle le redemande) : "
                     + " ; ".join(x["texte"] for x in choix_liste(c)))
        if consignes_texte(c):
            L.append("CONSIGNES PERMANENTES DE LA PERSONNE pour cette série (écrites avant tout "
                     "montage ; respecte-les dans CHAQUE action, et dis-le si une demande les "
                     "contredit) : " + consignes_texte(c, titre=False))
        # Le calque de l'exemple : ce que le plateau repose deja tout seul.
        cq = c.get("calque") or {}
        if cq.get("elements"):
            L.append("ÉLÉMENTS REPRIS DE L'EXEMPLE (posés tout seuls au même moment sur chaque prise, "
                     "rien à refaire) : " + "; ".join(
                         f"{e.get('nom')} ({ {'video': 'vidéo animée', 'image': 'image', 'texte': 'texte'}.get(e.get('nature'), 'image') }, "
                         f"{e.get('t0')}–{e.get('t1')} s de l'exemple"
                         + (f", réécrit « {e['texte_nous']} »" if e.get("texte_nous") and e["texte_nous"] != "?" else "")
                         + (", NOTRE VALEUR MANQUE" if e.get("texte_nous") == "?" else "")
                         # Fonctionnalité ajoutée : remplace par un fichier a nous.
                         + (", REMPLACÉ par une image/vidéo de la personne" if e.get("remplace") else "")
                         # Fonctionnalité ajoutée : declenche par ce qui est dit.
                         + (f", DÉCLENCHÉ quand la personne dit « {e['declencheur']} » ("
                            + ("au-dessus de la tête" if e.get("decl_place") == "tete" else "à sa place de l'exemple")
                            + ", plus à son moment fixe)" if e.get("declencheur") else "")
                         + (", mis de côté" if e.get("off") else "") + ")"
                         for e in cq["elements"])
                     + f". Sous-titres : majuscules {bool(st.get('subtitle_maj'))}, "
                       f"hauteur {st.get('subtitle_y') or 0.75}, taille {st.get('subtitle_size')}.")
        L.append("Catégories, dans l'ordre :")
        for sl in c["slots"]:
            caps = sl.get("captions") or []
            role = {"haut": "moitié haute", "bas": "moitié basse",
                    "etape": "étape (texte dans la bande, sans clip)"}.get(sl.get("split_role"), "")
            # La longueur REELLE des clips: sans elle, « raccourcis de
            # 0,3 s » sur une duree « auto » n'a pas de point de depart.
            longs = ""
            if sl.get("split_role") != "etape":
                ds = sorted(d for d in (remixer.probe(f)[0] for f in
                            remixer.slot_clips(SERIES_DIR / c["id"], sl)) if d)
                if ds:
                    longs = (f" (clips de {_s(ds[0])} s)" if len(ds) == 1 or ds[-1] - ds[0] < 0.05
                             else f" ({len(ds)} clips de {_s(ds[0])} à {_s(ds[-1])} s)")
                else:
                    longs = " (aucun clip)"
                # Les clips PAR LEUR NOM, avec la partie gardee : c'est ce
                # qui permet de dire « le deuxieme clip commence trop tot ».
                pc = sl.get("par_clip") or {}
                det = []
                for f in remixer.slot_clips(SERIES_DIR / c["id"], sl)[:8]:
                    n_ = os.path.basename(str(f))
                    r_ = pc.get(n_) or {}
                    d_ = remixer.probe(f)[0] or 0.0
                    y_ = (sl.get("sync") or {}).get(n_) or {}
                    det.append(f"{n_} {_s(d_)} s" + (
                        f" (gardé {_s(float(r_.get('debut') or 0))}–{_s(float(r_.get('fin') or d_))}"
                        + (", choisi à la main : n'y touche que si on te le demande" if r_.get("main") else "") + ")"
                        if r_.get("debut") or r_.get("fin") else "")
                        + (f" (rendez-vous à {_s(float(y_['ancre']))} s)" if y_.get("ancre") is not None else "")
                        + (f" (réaction à {_s(float(y_['depart']))} s)" if y_.get("depart") is not None else "")
                        + (f" (étapes calées : {len(y_['etapes'])})" if y_.get("etapes") else ""))
                if det:
                    longs += " [" + " ; ".join(det) + "]"
            # Un rail du haut n'a pas de duree : il tient `relais` secondes
            # puis passe la main au rail suivant, ou va au bout de son clip.
            if sl.get("split_role") == "haut":
                tient = (f" tient {_s(float(sl['relais']))} s puis passe la main (relais)"
                         if sl.get("relais") else " passe en entier (relais 0)")
            elif sl.get("split_role") == "bas":
                nb = len(remixer.bas_slots(c))
                tient = (" passe en entier, donne la longueur de la vidéo" if nb < 2 else
                         f" passe en entier ({nb} catégories « bas » s'enchaînent, le haut "
                         "change à chaque jonction)")
            else:
                tient = f" durée {_duree_txt(sl)}"
            L.append(f"  « {sl['name']} »" + (f" [{role}]" if role else "")
                     + tient + longs
                     + (" · garde son son" if sl.get("son") else "")
                     # Fonctionnalité ajoutée : reprise du plan de l'exemple.
                     + (f" · plans de l'exemple {sl['plans']}" if sl.get("plans") else "")
                     + (" · REPREND SON PLAN DE L'EXEMPLE" if sl.get("reprendre_exemple") else "")
                     # Fonctionnalité ajoutée : réaction fond vert.
                     + (" · RÉACTION FOND VERT (posée sur la vidéo principale)"
                        if sl.get("reaction_vert") else "")
                     # Fonctionnalité ajoutée : accroche au-dessus de la tête.
                     + (f" · ACCROCHE AU-DESSUS DE LA TÊTE (taille {sl['accroche_tete']}, "
                        f"ce qui suit « | » va dans la bande)" if sl.get("accroche_tete") else "")
                     + (" · MISE DE CÔTÉ" if sl.get("off") else "")
                     + (f" · texte en {sl['text_pos']}" if sl.get("text_pos") else "")
                     + (" · textes : " + " | ".join(f"« {t} »" for t in caps[:6])
                        + (f" (+{len(caps) - 6})" if len(caps) > 6 else "") if caps else " · sans texte"))
        # La FRISE de l'editeur: sans elle, « change le texte du debut »
        # visait les textes des categories, que l'editeur allume ne
        # dessine plus — le changement ne se voyait pas dans la video.
        ed = c.get("editor") or {}
        par = {x["id"]: x["name"] for x in c["slots"]}
        if ed.get("actif"):
            L.append("FRISE DE L'ÉDITEUR : ACTIVE — les textes à l'écran sont CES blocs "
                     "(les textes des catégories ne sont pas dessinés)"
                     + (" — SAUF LA BANDE DU SPLIT : le texte du premier rail du haut et "
                        "les étapes viennent de `textes` de LEUR catégorie, jamais d'un bloc"
                        if st.get("split") else "") + " :")
            for n, bl in enumerate(remixer.editor_blocs(c) or [], 1):
                de = (bl.get("debut") or {})
                fi = (bl.get("fin") or {})
                pos = next((k for k, v in IA_BLOC_Y.items()
                            if v is not None and bl.get("text_y") is not None
                            and abs(v - bl["text_y"]) < 0.08), None)
                L.append(f"  bloc {n} [id {bl.get('id')}] « {bl.get('texte')} » : de « "
                         f"{par.get(de.get('slot'), '?')} »"
                         + (f" {float(de.get('off') or 0):+g} s" if de.get("off") else "")
                         + " jusqu'à " + (f"« {par.get(fi.get('slot'), '?')} »"
                                         + (f" {float(fi.get('off') or 0):+g} s" if fi.get("off") else "")
                                         if fi.get("slot") else "la fin")
                         + (f" · {pos}" if pos else (" · haut" if bl.get("text_y") is None else
                                                     f" · y {bl['text_y']:.2f}"))
                         + (f" · taille {int(bl['caption_size'])}" if bl.get("caption_size") else "")
                         + (f" · style {bl['style']}" if bl.get("style") else ""))
            if not remixer.editor_blocs(c):
                L.append("  (aucun bloc)" if st.get("split") else
                         "  (aucun bloc : la vidéo sort sans texte)")
        else:
            L.append("FRISE DE L'ÉDITEUR : éteinte — les textes à l'écran sont ceux des catégories.")
        des = c.get("descriptions") or []
        if des:
            L.append(f"Légendes du post ({len(des)}) : " + " | ".join(d[:120] for d in des[:3]))
    if c:
        vd = vrac_dir(c["id"])
        libres = [os.path.basename(str(f)) for f in
                  (sorted(remixer.list_media(str(vd), remixer.VIDEO_EXTS)) if vd.is_dir() else [])]
        if libres:
            L.append(f"CLIPS PAS ENCORE PLACÉS ({len(libres)}), dans aucune catégorie : "
                     + ", ".join(libres[:20]))
    try:
        # Ce que le moteur est OBLIGE de mal faire (`serie_obstacles`) : le
        # Monteur doit pouvoir repondre a « pourquoi on voit le setup ? ».
        try:
            obs = serie_obstacles(c["id"], c)
        except Exception:                                       # noqa: BLE001
            obs = []
        if obs:
            L.append("CE QUI M'OBLIGE À MAL FAIRE (calculé par l'app, c'est sûr) :\n"
                     + "\n".join("  - " + o for o in obs))
        L.append(ia_buffer_etat(camp, c))
    except Exception:                                           # noqa: BLE001
        pass                    # Buffer injoignable : le reste de l'etat suffit
    return "\n".join(L)


def derniere_video(c):
    od = Path(remixer.output_dir(SERIES_DIR / c["id"], c))
    vids = sorted(od.glob("*.mp4"), key=lambda f: f.stat().st_mtime) if od.exists() else []
    return vids[-1] if vids else None


# Une demande qui parle de ce qu'on VOIT: on joint la derniere video
# exportee, six images. Pas pour une question de paie ou d'objectif — des
# images inutiles ralentissent la reponse et puisent dans l'abonnement.
PARLE_DE_L_IMAGE = re.compile(
    r"vid[ée]o|image|plan|texte|écrit|ecrit|cadr|hook|accroche|on voit|regarde|"
    r"coupe|sombre|flou|gros|petit|début|debut|fin\b|écran|ecran", re.I)


def ia_images_video(c, demande):
    if not c or not PARLE_DE_L_IMAGE.search(demande or ""):
        return []
    v = derniere_video(c)
    if not v:
        return []
    d = ia.duree(v)
    out = []
    for i in range(6):
        t = d * (i + 0.5) / 6
        out.append((f"Dernière vidéo exportée de « {c['name']} » ({_s(d)} s), image à {_s(t)} s",
                    ia.image(v, t)))
    return out


def ia_regard(c):
    """CE QUE CLAUDE VOIT quand on lui decrit un montage dans la serie
    (22/11 : « qu'il fasse en fonction de la video, meme si on n'est pas
    ultra precis »). Trois choses, dans l'ordre ou un monteur les regarde :
    la video exemple plan par plan, UN clip de chaque categorie avec ce qui
    y est DIT (la transcription deja faite — on n'en lance pas, ce serait
    des minutes), et la derniere video exportee. -> (images, texte).
    Plafonne a ~26 images (~8 000 jetons) : c'est un seul appel."""
    images, paroles = [], []
    ed = exemple_dir(c["id"])
    plans = sorted(ed.glob("plan-*.jpg"), key=lambda f: int(re.sub(r"\D", "", f.stem) or 0)) if ed.is_dir() else []
    for f in plans[:10]:
        images.append((f"Vidéo exemple (la référence du client), {f.stem.replace('-', ' ')}", f.read_bytes()))
    for sl in c["slots"][:14]:
        if sl.get("split_role") == "etape":
            continue
        clips = remixer.slot_clips(SERIES_DIR / c["id"], sl)
        if not clips:
            continue
        f = clips[0]
        d = ia.duree(f) or 0.0
        if d:
            images.append((f"Catégorie « {sl['name']} » — un de ses {len(clips)} clip(s), "
                           f"« {Path(f).name} » ({_s(d)} s), image au milieu", ia.image(f, d * 0.5)))
        mots = transcription.en_cache(str(f)) if sl.get("son") or c["settings"].get("parle") else None
        if mots:
            dit = " ".join(str(m[0]).strip() for m in mots)[:400]
            paroles.append(f"- « {sl['name']} », clip « {Path(f).name} » ({_s(d)} s) : {dit}")
    # Les clips PAS ENCORE PLACES : c'est d'eux qu'on parle quand on dit
    # « le clip ou je suis assis va dans la partie 2 ».
    vd = vrac_dir(c["id"])
    for f in (sorted(remixer.list_media(str(vd), remixer.VIDEO_EXTS)) if vd.is_dir() else [])[:6]:
        d = ia.duree(f) or 0.0
        if d:
            images.append((f"Clip PAS ENCORE PLACÉ « {Path(f).name} » ({_s(d)} s), image au milieu",
                           ia.image(f, d * 0.5)))
    v = derniere_video(c)
    if v:
        d = ia.duree(v) or 0.0
        for i in range(6 if d else 0):
            t = d * (i + 0.5) / 6
            images.append((f"Dernière vidéo exportée de « {c['name']} » ({_s(d)} s), image à {_s(t)} s",
                           ia.image(v, t)))
    texte = ("\nCE QUI EST DIT DANS LES CLIPS (transcriptions) :\n" + "\n".join(paroles)) if paroles else ""
    return images[:26], texte


def _champs_categorie(a, sl=None):
    """Les champs d'une action `categorie` -> (corps du PUT pour ce slot,
    phrases). `sl` = l'etat actuel, pour dire « avant -> apres »."""
    sl = sl or {}
    body, dit = {}, []
    # Claude met parfois le texte d'une etape dans `texte` (le champ des
    # blocs de la frise) au lieu de `textes` : le 22/11, « passe en split
    # avec 3 etapes » creait trois etapes VIDES. Un texte seul = la liste.
    if a.get("textes") is None and str(a.get("texte") or "").strip():
        a = dict(a, textes=[a["texte"]])
    if a.get("nom") and a["nom"].strip() != sl.get("name"):
        body["name"] = a["nom"].strip()[:40]
        dit.append(f"renommée « {body['name']} »")
    # UN RAIL DU HAUT n'a pas de duree de clip : ce qu'on regle, c'est
    # combien de temps il tient avant de passer la main (`relais`). Avant
    # le 23/11, « la reaction dure 4 s » posait dur_min/dur_max sur le
    # rail — que le moteur ignore — et le Monteur repondait « c'est fait ».
    role = a.get("role") if a.get("role") is not None else sl.get("split_role")
    if role == "haut":
        rl = a.get("relais")
        if rl is None and (a.get("dur_min") is not None or a.get("dur_max") is not None):
            rl = a.get("dur_max") if a.get("dur_max") is not None else a.get("dur_min")
        a = dict(a, dur_min=None, dur_max=None)
        if rl is not None:
            rl = _nombre(rl)
            if abs(rl - float(sl.get("relais") or 0)) > 0.005:
                body["relais"] = round(rl, 2) if rl >= 0.3 else 0
                dit.append(f"tient {rl:g} s en haut puis passe la main".replace(".", ",")
                           if rl >= 0.3 else "tient jusqu'au bout de son clip")
    if a.get("dur_min") is not None or a.get("dur_max") is not None:
        lo = a.get("dur_min") if a.get("dur_min") is not None else a.get("dur_max")
        hi = a.get("dur_max") if a.get("dur_max") is not None else lo
        lo, hi = sorted((max(0.0, float(lo)), max(0.0, float(hi))))
        body.update(dur_min=round(lo, 2), dur_max=round(hi, 2))
        neuf = {"dur_min": lo, "dur_max": hi}
        dit.append(f"durée {_duree_txt(sl)} → {_duree_txt(neuf)}" if sl
                   else f"durée {_duree_txt(neuf)}")
        if sl.get("complet") and a.get("complet") is None:
            body["complet"] = 0
    if a.get("complet") is not None and bool(a["complet"]) != bool(sl.get("complet")):
        body["complet"] = 1 if a["complet"] else 0
        dit.append("chaque clip en entier" if a["complet"] else "plus en entier")
    if a.get("textes") is not None:
        t = [str(x).strip() for x in a["textes"] if str(x).strip()]
        if t != (sl.get("captions") or []):
            body["captions"] = t
            dit.append(("textes → " + " | ".join(f"« {x} »" for x in t[:3])
                        + (f" (+{len(t) - 3})" if len(t) > 3 else "")) if t else "plus de texte")
    if a.get("position_texte") and a["position_texte"] != sl.get("text_pos"):
        body["text_pos"] = a["position_texte"]
        dit.append(f"texte en {a['position_texte']}")
    if a.get("son") is not None and bool(a["son"]) != bool(sl.get("son")):
        body["son"] = 1 if a["son"] else 0
        dit.append("garde son son" if a["son"] else "son coupé")
    if a.get("consigne") is not None and a["consigne"].strip() != (sl.get("consigne") or ""):
        body["consigne"] = a["consigne"].strip()
        dit.append(f"à filmer : {body['consigne'][:80]}")
    if a.get("script") is not None and a["script"].strip() != (sl.get("script") or ""):
        body["script"] = a["script"].strip()
        dit.append(f"script : {body['script'][:80]}")
    if a.get("miroir") is not None and bool(a["miroir"]) != bool(sl.get("flip")):
        body["flip"] = bool(a["miroir"])
        dit.append("miroir" if a["miroir"] else "sans miroir")
    if a.get("silences") is not None and (a["silences"] or "") != (sl.get("silences") or ""):
        body["silences"] = a["silences"] if a["silences"] in remixer.SILENCES else ""
        dit.append({"bords": "silences coupés au début et à la fin",
                    "tous": "tous les silences coupés (jump cuts)"}.get(body["silences"], "silences gardés"))
    if a.get("role") is not None and (a["role"] or "") != (sl.get("split_role") or ""):
        body["split_role"] = a["role"] or ""
        dit.append({"haut": "en haut du split", "bas": "en bas du split",
                    "etape": "étape de la bande"}.get(a["role"], "plan plein cadre"))
    if a.get("musique_ici") is not None and bool(a["musique_ici"]) != bool(sl.get("musique_ici")):
        body["musique_ici"] = bool(a["musique_ici"])
        dit.append("la musique entre ici" if a["musique_ici"] else "la musique n'entre plus ici")
    # Fonctionnalité ajoutée : reprendre le plan de la video exemple. Il
    # faut des plans de l'exemple lies a la categorie, et pas un rail.
    if a.get("reprendre_exemple") is not None \
            and bool(a["reprendre_exemple"]) != bool(sl.get("reprendre_exemple")):
        if a["reprendre_exemple"] and (not sl.get("plans") or sl.get("split_role")):
            dit.append("ne peut pas reprendre l'exemple (aucun plan de l'exemple lié"
                       + (", ou rail de split" if sl.get("split_role") else "") + ")")
        else:
            body["reprendre_exemple"] = bool(a["reprendre_exemple"])
            dit.append("reprend son plan de la vidéo exemple" if a["reprendre_exemple"]
                       else "reprend des clips filmés")
    # Fonctionnalité ajoutée : réaction sur fond vert (fond vert retiré,
    # posée en petit sur la vidéo principale, coin alterné, sans son).
    if a.get("reaction_vert") is not None \
            and bool(a["reaction_vert"]) != bool(sl.get("reaction_vert")):
        body["reaction_vert"] = bool(a["reaction_vert"])
        dit.append("réaction fond vert posée en petit sur la vidéo principale"
                   if a["reaction_vert"] else "n'est plus une réaction fond vert")
    # Fonctionnalité ajoutée : accroche au-dessus de la tete (split). La
    # valeur = la taille du texte, 0 = retour dans la bande.
    if a.get("accroche_tete") is not None:
        v = int(_nombre(a["accroche_tete"]) or 0)
        v = max(20, min(v, 300)) if v > 0 else 0
        if v != int(sl.get("accroche_tete") or 0):
            body["accroche_tete"] = v
            dit.append(f"accroche au-dessus de la tête (taille {v}) ; 2e ligne après « | » dans la bande"
                       if v else "accroche dans la bande")
    # Zoom et transition : on calcule sur une COPIE ce que la demande
    # donnerait, et on n'envoie que ce qui change.
    avant = (remixer.zoom_du_slot(sl), remixer.transition_du_slot(sl))
    essai = {k: sl.get(k) for k in ("split_role", "zoom_anim", "transition", "transition_dur")}
    zoom = None
    if a.get("zoom_de") is not None or a.get("zoom_a") is not None:
        z0 = avant[0] or (1.0, 1.0)
        zoom = (_nombre(a.get("zoom_de")) or (z0[0] if a.get("zoom_de") is None else 1.0),
                _nombre(a.get("zoom_a")) or (z0[1] if a.get("zoom_a") is None else 1.0))
    mouvement_slot(essai, zoom, a.get("transition"), a.get("transition_duree"))
    apres = (remixer.zoom_du_slot(essai), remixer.transition_du_slot(essai))
    if apres[0] != avant[0]:
        body["zoom_anim"] = essai.get("zoom_anim") or {}
        dit.extend(mouvement_dit(apres[0], None) or ["sans zoom"])
    if apres[1] != avant[1]:
        body["transition"] = essai.get("transition") or ""
        body["transition_dur"] = essai.get("transition_dur") or 0
        dit.extend(mouvement_dit(None, apres[1][0] if apres[1] else None) or ["coupe sèche"])
    # Le punch-in alterne a chaque jump cut (1 = aucun).
    if a.get("punch_in") is not None:
        pz = remixer.punch_du_slot({"punch_in": _nombre(a.get("punch_in"))}) or 0
        if abs(pz - (remixer.punch_du_slot(sl) or 0)) > 0.004:
            body["punch_in"] = pz
            nb = str(pz).replace(".", ",")
            dit.append(f"punch-in ×{nb} à chaque coupe, une coupe sur deux" if pz else "plus de punch-in")
    # Accelere : une vitesse FIXE sur la categorie (la route la borne a
    # [1, 4]) ; 1 = on revient au tirage de la serie.
    if a.get("vitesse") is not None:
        v = _nombre(a.get("vitesse"))
        v = round(min(4.0, v), 2) if v > 1.04 else 0.0
        if abs(v - vitesse_slot(sl)) > 0.004:
            body["speed_min"] = body["speed_max"] = v
            dit.append(mouvement_dit(None, None, v)[0] if v else "vitesse normale")
    return body, dit


def ia_traduire(actions, camp_id=None, serie_id=None, auto=False):
    """Actions de Claude -> [{texte, requetes, erreur}]. Rien n'est ecrit
    ici: on lit l'etat pour viser juste et dire « avant -> apres ». Les
    requetes visent les routes de l'interface, qui gardent leurs gardes."""
    noms = _series_noms()
    ouverte = load_serie(serie_id) if serie_id else None
    if ouverte and not camp_id:
        camp_id = ouverte.get("campaign_id")
    camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
    if not ouverte and camp:
        ses = [i for i, _, k in noms if str(k or "") == str(camp["id"])]
        ouverte = load_serie(ses[0]) if len(ses) == 1 else None
    series = {}

    def serie(nom):
        if nom and (not ouverte or _norme(nom) != _norme(ouverte["name"])):
            x = _trouver(nom, noms, lambda t: t[1])
            if not x:
                return None, f"Série « {nom} » introuvable"
            cid = x[0]
        elif ouverte:
            cid = ouverte["id"]
        else:
            return None, "Ouvre une série d'abord, ou dis laquelle"
        if cid not in series:
            series[cid] = load_serie(cid)
        return series[cid], ""

    out = []
    for a in actions or []:
        if not isinstance(a, dict):
            continue
        ty = a.get("type")
        try:
            if ty in ("categorie", "nouvelle_categorie", "ordre", "serie", "generer",
                      "texte_video", "moments", "calage", "buffer", "ranger", "repris"):
                c, err = serie(a.get("serie"))
                if not c:
                    out.append({"texte": err, "requetes": [], "erreur": True})
                    continue
                url = f"/api/series/{c['id']}"
                tete = f"« {c['name']} »" if not ouverte or c["id"] != ouverte["id"] else ""
            if ty == "categorie":
                sl = _trouver(a.get("categorie"), c["slots"], lambda x: x["name"])
                if not sl:
                    out.append({"texte": f"Catégorie « {a.get('categorie')} » introuvable"
                                + (f" dans {tete}" if tete else ""), "requetes": [], "erreur": True})
                    continue
                body, dit = _champs_categorie(a, sl)
                req = []
                if body:
                    req.append({"m": "PUT", "url": url, "body": {"slots": [
                        dict(body, id=x["id"]) if x["id"] == sl["id"] else {"id": x["id"]}
                        for x in c["slots"]]}})
                if a.get("mise_de_cote") is not None and bool(a["mise_de_cote"]) != bool(sl.get("off")):
                    req.append({"m": "POST", "url": url + "/hide",
                                "body": {"slot": sl["id"], "hidden": bool(a["mise_de_cote"])}})
                    dit.append("mise de côté" if a["mise_de_cote"] else "remise au tirage")
                if req:
                    out.append({"texte": (tete + " " if tete else "") + f"« {sl['name']} » : " + ", ".join(dit),
                                "requetes": req})
            elif ty == "nouvelle_categorie":
                # Sans le numero: une serie liee a un dossier numerote
                # elle-meme ses categories (« 11-CTA » devenait « 11-11-CTA »).
                nom = re.sub(r"^\d+\s*[-_.]\s*", "",
                             (a.get("nom") or a.get("categorie") or "").strip())[:40]
                if not nom:
                    continue
                body, dit = _champs_categorie(dict(a, nom=None))
                out.append({"texte": (tete + " " if tete else "") + f"nouvelle catégorie « {nom} »"
                            + (" : " + ", ".join(dit) if dit else ""),
                            "requetes": [{"m": "NOUVELLE", "url": url, "nom": nom, "champs": body}]})
            elif ty == "ordre":
                vus, ids = set(), []
                for n in a.get("ordre") or []:
                    sl = _trouver(n, c["slots"], lambda x: x["name"])
                    if sl and sl["id"] not in vus:
                        vus.add(sl["id"]); ids.append(sl["id"])
                ids += [x["id"] for x in c["slots"] if x["id"] not in vus]
                if ids == [x["id"] for x in c["slots"]]:
                    continue
                par = {x["id"]: x["name"] for x in c["slots"]}
                out.append({"texte": (tete + " " if tete else "") + "ordre : " + " → ".join(par[i] for i in ids),
                            "requetes": [{"m": "PUT", "url": url, "body": {"slots": [{"id": i} for i in ids]}}]})
            elif ty == "serie":
                st, body, dit, regl = c["settings"], {}, [], {}
                if a.get("envoi_auto_jour") is not None:
                    n = max(0, min(int(a["envoi_auto_jour"]), 50))
                    if n != int(c.get("auto_jour") or 0):
                        body["auto_jour"] = n
                        dit.append(f"envoi auto {int(c.get('auto_jour') or 0)} → {n}/jour")
                if a.get("taille_texte") and int(a["taille_texte"]) != int(st.get("caption_size") or 0):
                    regl["caption_size"] = max(20, min(int(a["taille_texte"]), 200))
                    dit.append(f"taille du texte {st.get('caption_size')} → {regl['caption_size']}")
                if a.get("style_texte") and a["style_texte"] != st.get("caption_style"):
                    regl["caption_style"] = a["style_texte"]
                    dit.append(f"style du texte → {a['style_texte']}")
                if a.get("melanger_ordre") is not None and bool(a["melanger_ordre"]) != bool(st.get("shuffle_slots")):
                    regl["shuffle_slots"] = bool(a["melanger_ordre"])
                    dit.append("ordre des catégories mélangé" if a["melanger_ordre"] else "ordre fixe")
                if a.get("musique_volume") is not None:
                    v = round(max(0.0, min(float(a["musique_volume"]), 3.0)), 2)
                    if v != st.get("music_volume_max"):
                        regl.update(music_volume_min=v, music_volume_max=v)
                        dit.append(f"volume de la musique {st.get('music_volume_max')} → {v}")
                if a.get("sans_musique") is not None and bool(a["sans_musique"]) != bool(st.get("mute")):
                    regl["mute"] = 1 if a["sans_musique"] else 0
                    dit.append("sans musique" if a["sans_musique"] else "avec musique")
                if a.get("sans_son") is not None and bool(a["sans_son"]) != bool(st.get("sans_son")):
                    regl["sans_son"] = 1 if a["sans_son"] else 0
                    dit.append("vidéo SANS SON (ni voix, ni musique)" if a["sans_son"]
                               else "le son revient")
                if a.get("split") is not None and bool(a["split"]) != bool(st.get("split")):
                    regl["split"] = 1 if a["split"] else 0
                    dit.append("SPLIT SCREEN" if a["split"] else "plein cadre")
                # Fonctionnalité ajoutée : split sans bande noire au milieu.
                if a.get("sans_bande") is not None and bool(a["sans_bande"]) != bool(st.get("split_sans_bande")):
                    regl["split_sans_bande"] = 1 if a["sans_bande"] else 0
                    dit.append("split sans bande (textes sur le clip du haut)" if a["sans_bande"]
                               else "split avec bande noire au milieu")
                # Fonctionnalité ajoutée : animation d'entree des sous-titres.
                if a.get("anim_sous_titres") is not None \
                        and str(a["anim_sous_titres"]) in remixer.SOUS_TITRE_ANIMS \
                        and str(a["anim_sous_titres"]) != str(st.get("subtitle_anim") or ""):
                    regl["subtitle_anim"] = str(a["anim_sous_titres"])
                    dit.append("sous-titres : " + {"": "apparition sèche", "fondu": "apparition en fondu",
                                                   "glisse": "fondu et légère montée"}[regl["subtitle_anim"]])
                # Les images auto (posees toutes seules sur ce qui est dit).
                if a.get("images_auto") is not None \
                        and bool(a["images_auto"]) != bool(int(st.get("images_auto", 1) or 0)):
                    regl["images_auto"] = 1 if a["images_auto"] else 0
                    dit.append("images auto sur ce qui est dit" if a["images_auto"]
                               else "plus d'images auto")
                # Sous-titres caches : la serie reste parlee (images par mot,
                # calque), rien ne s'ecrit a l'ecran.
                if a.get("sous_titres_caches") is not None \
                        and bool(a["sous_titres_caches"]) != bool(st.get("subtitle_cache")):
                    regl["subtitle_cache"] = 1 if a["sous_titres_caches"] else 0
                    dit.append("sous-titres cachés (les images par mot restent)" if a["sous_titres_caches"]
                               else "sous-titres affichés")
                if a.get("parle") is not None and bool(a["parle"]) != bool(st.get("parle")):
                    regl["parle"] = 1 if a["parle"] else 0
                    if a["parle"]:
                        regl.update(music_volume_min=0.1, music_volume_max=0.1)
                    dit.append("série parlée (sous-titres auto)" if a["parle"] else "plus de sous-titres auto")
                # « Plus de sous-titres » doit vouloir dire PLUS RIEN d'ecrit :
                # `parle` a 0 laissait les captions de la frise allumees, qui
                # ecrivent elles aussi ce qui est dit.
                if a.get("parle") is not None and a.get("sous_titres_caches") is None \
                        and bool(st.get("subtitle_cache")) == bool(a["parle"]):
                    regl["subtitle_cache"] = 0 if a["parle"] else 1
                # Ce que la personne demande devient un CHOIX (VERROUS) : meme
                # deja en place, il est retenu, et plus rien d'automatique ne
                # le defait (nouvel exemple, relecture, controle).
                voulus = {}
                if a.get("sous_titres_caches") is not None:
                    voulus["subtitle_cache"] = 1 if a["sous_titres_caches"] else 0
                elif a.get("parle") is not None:
                    voulus["subtitle_cache"] = 0 if a["parle"] else 1
                for cle, k in (("sans_musique", "mute"), ("sans_son", "sans_son"),
                               ("images_auto", "images_auto")):
                    if a.get(cle) is not None:
                        voulus[k] = 1 if a[cle] else 0
                for k in ("caption_size", "caption_style", "subtitle_anim", "music_volume_max"):
                    if k in regl:
                        voulus[k] = regl[k]
                choix = c.get("choix") or {}
                if auto:
                    # Claude regle tout seul (exemple, controle) : il ne touche
                    # pas a ce que la personne a choisi, et il le sait.
                    for k, v in voulus.items():
                        if k in choix and choix[k] != v:
                            regl.pop(k, None)
                            if k == "music_volume_max":
                                regl.pop("music_volume_min", None)
                            dit.append(f"« {VERROUS[k](choix[k])} » gardé : c'est le choix de la personne")
                else:
                    neufs = {k: v for k, v in voulus.items() if choix.get(k) != v}
                    if neufs:
                        body["choisir"] = neufs
                        if not regl and not dit:
                            dit.append(", ".join(VERROUS[k](v) for k, v in neufs.items())
                                       + " (gardé pour toutes les vidéos)")
                if a.get("prise") is not None and bool(a["prise"]) != bool(c.get("prise")):
                    body["prise"] = bool(a["prise"])
                    dit.append("une prise par vidéo" if a["prise"] else "clips tirés au sort (plus une prise par vidéo)")
                if a.get("images_mots") is not None:
                    regles = [{"mot": str((x or {}).get("mot") or "").strip()[:60],
                               "fin": "suivant" if (x or {}).get("fin") == "suivant" else "phrase"}
                              for x in a["images_mots"] if str((x or {}).get("mot") or "").strip()]
                    # Fonctionnalité ajoutée : place et taille de l'image de
                    # chaque mot. Non dites = celles déjà réglées pour ce mot
                    # (la liste est envoyée en entier, elle les effacerait).
                    avant = {str(r.get("mot") or "").lower(): r for r in (c.get("images_regles") or [])}
                    noms_place = {"tete": "au-dessus de la tête", "haut": "en haut",
                                  "centre": "au centre", "bas": "en bas"}
                    for r, x in zip(regles, [x for x in a["images_mots"] if str((x or {}).get("mot") or "").strip()]):
                        vieux = avant.get(r["mot"].lower()) or {}
                        place = x.get("place") or vieux.get("place")
                        taille = x.get("taille") if x.get("taille") is not None else vieux.get("taille")
                        if place:
                            r["place"] = place
                        if taille:
                            r["taille"] = taille
                        if x.get("place") or x.get("taille") is not None:
                            dit.append(f"image de « {r['mot']} » : "
                                       + noms_place.get(r.get("place") or "tete", "au-dessus de la tête")
                                       + (f", {round(float(r['taille']) * 100)} % de large" if r.get("taille") else ""))
                    body["images_regles"] = regles
                    dit.append("images par mot : " + (", ".join(r["mot"] for r in regles) or "aucune"))
                if a.get("regles_prise") is not None and str(a["regles_prise"]).strip() != str(c.get("prise_notes") or "").strip():
                    body["prise_notes"] = str(a["regles_prise"]).strip()[:2000]
                    dit.append("règles relues à chaque prise : « " + body["prise_notes"][:160] + " »")
                if a.get("legendes_post") is not None:
                    body["descriptions"] = [str(x) for x in a["legendes_post"] if str(x).strip()]
                    dit.append(f"{len(body['descriptions'])} légende(s) de post")
                if regl:
                    body["settings"] = regl
                if body:
                    out.append({"texte": (tete or f"« {c['name']} »") + " : " + ", ".join(dit),
                                "requetes": [{"m": "PUT", "url": url, "body": body}]})
            elif ty == "texte_video":
                r = ia_bloc(a, c)
                if r.get("erreur"):
                    out.append({"texte": (tete + " " if tete else "") + r["texte"],
                                "requetes": [], "erreur": True})
                elif r:
                    out.append({"texte": (tete + " " if tete else "") + r["texte"],
                                "requetes": [{"m": "PUT", "url": url,
                                              "body": {"editor": r["editor"]}}]})
            elif ty == "ranger":
                # METTRE UN CLIP DANS UNE PARTIE, parce qu'on le lui a dit :
                # « au pire, il explique au monteur comment les utiliser ».
                dest = _trouver(a.get("categorie"), c["slots"], lambda x: x["name"])
                if not dest or dest.get("split_role") == "etape":
                    out.append({"texte": f"Catégorie « {a.get('categorie')} » introuvable",
                                "requetes": [], "erreur": True})
                    continue
                vd = vrac_dir(c["id"])
                libres = [os.path.basename(str(f)) for f in
                          (remixer.list_media(str(vd), remixer.VIDEO_EXTS) if vd.is_dir() else [])]
                places = {os.path.basename(str(f)): x for x in c["slots"]
                          if x.get("split_role") != "etape" and not x.get("incrust")
                          for f in remixer.slot_clips_all(SERIES_DIR / c["id"], x)}
                cl = os.path.basename(str(a.get("clip") or "").strip())
                nom = cl if cl in libres or cl in places else \
                    _trouver(cl, libres + list(places), lambda t: t)
                if not nom:
                    out.append({"texte": f"Clip « {cl} » introuvable", "requetes": [], "erreur": True})
                    continue
                if nom in libres:
                    out.append({"texte": f"« {nom} » → « {dest['name']} »",
                                "requetes": [{"m": "POST", "url": url + "/vrac/ranger",
                                              "body": {"clip": nom, "slot": dest["id"]}}]})
                elif places[nom]["id"] != dest["id"]:
                    out.append({"texte": f"« {nom} » : « {places[nom]['name']} » → « {dest['name']} »",
                                "requetes": [{"m": "POST", "url": url + "/clip/deplacer",
                                              "body": {"clip": nom, "de": places[nom]["id"],
                                                       "vers": dest["id"]}}]})
            elif ty == "repris":
                # UN ELEMENT DU CALQUE DE L'EXEMPLE (25/11, « je veux qu'il
                # remplace l'image du code par un autre code si je le dis au
                # monteur ») : changer son texte, l'enlever, le remettre.
                els = (c.get("calque") or {}).get("elements") or []
                e = _trouver(a.get("element"), els, lambda x: x.get("nom") or "")
                if not e:
                    out.append({"texte": f"Élément « {a.get('element')} » introuvable dans ce qui est "
                                         "repris de la vidéo exemple", "requetes": [], "erreur": True})
                    continue
                corps, dit = {"id": e.get("id")}, []
                val = str(a.get("valeur") or "").strip()
                if val:
                    if e.get("nature") != "texte" and not e.get("texte_nous"):
                        out.append({"texte": f"« {e.get('nom')} » est une image : pour la remplacer, "
                                             "dépose ton fichier sur sa vignette (« Repris de l'exemple », "
                                             "carte Vidéo exemple)", "requetes": [], "erreur": True})
                        continue
                    if val != str(e.get("texte_nous") or ""):
                        corps["texte"] = val[:200]
                        avant = e.get("texte_nous") or e.get("texte") or ""
                        dit.append(f"« {avant} » → « {val} »" if avant and avant != "?" else f"écrit « {val} »")
                # Fonctionnalité ajoutée : revenir a l'element de l'exemple
                # quand la personne l'avait remplace par un fichier a elle.
                if a.get("original") and e.get("remplace"):
                    corps["original"] = True
                    dit.append("l'élément de l'exemple revient à la place de ton fichier")
                if a.get("garder") is not None and bool(a["garder"]) == bool(e.get("off")):
                    corps["off"] = not a["garder"]
                    dit.append("remis sur les vidéos" if a["garder"] else "n'est plus posé")
                # Fonctionnalité ajoutée : le lier a un mot ou une phrase dite.
                if a.get("declencheur") is not None:
                    dcl = str(a.get("declencheur") or "").strip()
                    place = "tete" if a.get("place_declencheur") == "tete" else "exemple"
                    if dcl != str(e.get("declencheur") or "") or (dcl and place != e.get("decl_place")):
                        corps["declencheur"] = dcl[:200]
                        corps["place"] = place
                        dit.append((f"posé quand tu dis « {dcl} »"
                                    + (" (au-dessus de la tête, jusqu'à la fin de la phrase)"
                                       if place == "tete" else " (à sa place de l'exemple, rejoué à chaque fois)"))
                                   if dcl else "revient à son moment de l'exemple")
                # Fonctionnalité ajoutée : échanger sa place avec un autre élément.
                if str(a.get("echanger_avec") or "").strip():
                    o = _trouver(a.get("echanger_avec"), els, lambda x: x.get("nom") or "")
                    if not o or o is e:
                        out.append({"texte": f"Élément « {a.get('echanger_avec')} » introuvable pour "
                                             "l'échange de place", "requetes": [], "erreur": True})
                        continue
                    corps["echanger"] = o.get("id")
                    dit.append(f"échange sa place avec « {o.get('nom')} »")
                if not dit:
                    continue
                out.append({"texte": f"Repris de l'exemple, « {e.get('nom')} » : " + ", ".join(dit),
                            "requetes": [{"m": "POST", "url": url + "/calque", "body": corps}]})
            elif ty == "buffer":
                # BRANCHER BUFFER. Relie la campagne et ses series a UN
                # compte deja connecte dans Buffer. Ni cle ni mot de passe
                # ici : sans cle, on dit ou la coller.
                def refus(t):
                    out.append({"texte": t, "requetes": [], "erreur": True})
                if not publisher.load_config().get("buffer_api_key"):
                    refus("La clé Buffer n'est pas branchée : colle-la dans l'onglet Publier "
                          "(« Avancé » en haut à droite de la série). Le monteur ne saisit pas de clé.")
                    continue
                chans = canaux_buffer()
                if not chans:
                    refus(_CANAUX.get("erreur") or "Aucun compte dans Buffer : connecte ton "
                          "Instagram sur buffer.com, puis redemande.")
                    continue
                cp = (plateau.campaign(int(c["campaign_id"]))
                      if str(c.get("campaign_id") or "").isdigit() else None)
                dispo = ", ".join("@" + _pseudo(x.get("name")) for x in chans)
                voulu = _pseudo(a.get("compte")) or _pseudo((cp or {}).get("ig_handle"))
                if not voulu and len(chans) == 1:
                    voulu = _pseudo(chans[0].get("name"))
                if not voulu:
                    refus(f"Dis quel compte brancher. Comptes connectés dans Buffer : {dispo}")
                    continue
                trouve = lambda L: next((x for x in L if voulu in (
                    _pseudo(x.get("name")), _pseudo(x.get("displayName")))), None)
                ch = trouve(chans)
                if not ch and time.time() - _CANAUX["t"] > 300:
                    # Peut-etre branche a l'instant : la liste gardee sept
                    # jours ne le sait pas. Un appel, parce qu'il le demande.
                    chans = canaux_buffer(frais=True)
                    ch = trouve(chans)
                    dispo = ", ".join("@" + _pseudo(x.get("name")) for x in chans)
                if not ch:
                    refus(f"@{voulu} n'est pas connecté dans Buffer (connectés : {dispo}). "
                          "Ajoute-le sur buffer.com d'abord.")
                    continue
                reqs, dit = [], []
                h = _pseudo((cp or {}).get("ig_handle"))
                if cp and not h:
                    # La campagne n'a pas de pseudo : on le pose, c'est lui
                    # qui la relie a son compte (`canal_campagne`).
                    reqs.append({"m": "PUT", "url": f"/api/campaigns/{cp['id']}",
                                 "body": {"ig_handle": "@" + voulu}})
                    dit.append(f"Instagram de la campagne « {cp['name']} » → @{voulu}")
                    h = voulu
                # Les series de la campagne (ou celle qui est ouverte). Une
                # serie suit le compte de sa campagne tant qu'elle n'en a
                # pas choisi d'autre : on ne la regle que si ca ne suffit pas.
                cibles = ([load_serie(i) for i, _n, k in noms
                           if cp and str(k or "") == str(cp["id"])] or [c])
                for sx in [x for x in cibles if x]:
                    suit = not sx.get("buffer_comptes") and h == voulu
                    if not suit and sx.get("buffer_comptes") != [ch["id"]]:
                        reqs.append({"m": "PUT", "url": f"/api/series/{sx['id']}",
                                     "body": {"buffer_comptes": [ch["id"]]}})
                        dit.append(f"« {sx['name']} » publie sur @{voulu}")
                if a.get("envoi_auto_jour") is not None:
                    n = max(0, min(int(a["envoi_auto_jour"]), 50))
                    if n != int(c.get("auto_jour") or 0):
                        reqs.append({"m": "PUT", "url": url, "body": {"auto_jour": n}})
                        dit.append(f"envoi auto {int(c.get('auto_jour') or 0)} → {n}/jour")
                if not reqs:
                    out.append({"texte": f"@{voulu} est déjà branché à Buffer pour "
                                + (f"« {cp['name']} »" if cp else f"« {c['name']} »"), "requetes": []})
                    continue
                out.append({"texte": "Buffer : " + " ; ".join(dit), "requetes": reqs})
            elif ty == "calage":
                if not c["settings"].get("split"):
                    out.append({"texte": "Le calage ne vaut que pour une série en split screen",
                                "requetes": [], "erreur": True})
                    continue
                mb = str(a.get("moment_bas") or "").strip()
                mh = str(a.get("moment_haut") or "").strip()
                body, dit = {}, []
                if mb and mh:
                    body.update(moment_bas=mb[:300], moment_haut=mh[:300])
                    dit.append(f"« {mh[:80]} » (haut) tombe sur « {mb[:80]} » (bas)")
                else:
                    body.update(moment_bas="", moment_haut="")
                body["etapes"] = bool(a.get("caler_etapes"))
                if body["etapes"]:
                    dit.append("chaque texte du milieu part quand son écran arrive en bas")
                if not dit:
                    continue
                out.append({"texte": (tete + " " if tete else "")
                            + "je regarde chaque clip et je cale : " + " ; ".join(dit),
                            "requetes": [{"m": "POST", "url": url + "/calage", "body": body}]})
            elif ty == "moments":
                sl = None
                if str(a.get("categorie") or "").strip():
                    sl = _trouver(a.get("categorie"), c["slots"], lambda x: x["name"])
                    if not sl:
                        out.append({"texte": f"Catégorie « {a.get('categorie')} » introuvable",
                                    "requetes": [], "erreur": True})
                        continue
                tous = {os.path.basename(str(f)): x for x in c["slots"]
                        if x.get("split_role") not in ("etape", "bas") and not x.get("incrust")
                        for f in remixer.slot_clips_all(SERIES_DIR / c["id"], x)}
                cl = os.path.basename(str(a.get("clip") or "").strip())
                if cl and cl not in tous:
                    proche = _trouver(cl, list(tous), lambda t: t)
                    if not proche:
                        out.append({"texte": f"Clip « {cl} » introuvable", "requetes": [],
                                    "erreur": True})
                        continue
                    cl = proche
                if not tous:
                    out.append({"texte": "Aucun clip à regarder dans cette série",
                                "requetes": [], "erreur": True})
                    continue
                body = {}
                if sl:
                    body["slot"] = sl["id"]
                if cl:
                    body["clip"] = cl
                ou = (f"« {cl} »" if cl else f"les clips de « {sl['name']} »" if sl
                      else "tous les clips")
                if a.get("entier"):
                    body["entier"] = True
                    dit = f"{ou} : repris en entier"
                elif a.get("coupe_debut") is not None or a.get("coupe_fin") is not None:
                    cd, cf = _nombre(a.get("coupe_debut")), _nombre(a.get("coupe_fin"))
                    body.update(coupe_debut=cd, coupe_fin=cf)
                    dit = (f"{ou} : " + " et ".join(
                        x for x in (f"{cd:g} s enlevées au début".replace(".", ",") if cd else "",
                                    f"{cf:g} s enlevées à la fin".replace(".", ",") if cf else "") if x))
                else:
                    cons = str(a.get("moment") or "").strip()
                    if _norme(cons) in ("bonsmoments", "bonmoment", ""):
                        cons = ""
                    body["consigne"] = cons
                    dit = (f"{ou} : je regarde chaque clip et je garde "
                           + (f"« {cons[:120]} »" if cons else "la partie utile (ni l'installation "
                              "de la caméra, ni la fin)"))
                out.append({"texte": (tete + " " if tete else "") + dit,
                            "requetes": [{"m": "POST", "url": url + "/moments", "body": body}]})
            elif ty == "generer":
                n = max(1, min(int(a.get("nombre") or 1), 20))
                out.append({"texte": f"exporter {n} vidéo{'s' if n > 1 else ''} de « {c['name']} »",
                            "requetes": [{"m": "GENERER", "serie": c["id"], "n": n}]})
            elif ty == "campagne":
                cp = camp
                if a.get("serie"):
                    x = _trouver(a["serie"], plateau.campaigns(), lambda t: t["name"])
                    cp = x or cp
                if not cp:
                    out.append({"texte": "Ouvre une campagne d'abord, ou dis laquelle",
                                "requetes": [], "erreur": True})
                    continue
                body, dit = {}, []
                def pose(col, val, lib):
                    if str(val) != str(cp.get(col) or ""):
                        body[col] = val
                        dit.append(f"{lib} {cp.get(col) or '—'} → {val if val != '' else '—'}")
                if a.get("nom"):
                    pose("name", a["nom"].strip(), "nom")
                if a.get("objectif_jour") is not None:
                    pose("daily_target", str(max(0, int(a["objectif_jour"]))), "objectif/jour")
                if a.get("paie_video") is not None:
                    pose("pay_per_video", f"{float(a['paie_video']):g}", "paie/vidéo")
                if a.get("cycle_paie") is not None:
                    v = str(a["cycle_paie"]).strip()
                    if plateau.cycle_valide(v) or v == "":
                        pose("pay_cycle", v, "cycle de paie")
                if a.get("date_paie"):
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a["date_paie"]):
                        pose("pay_anchor", a["date_paie"], "jour de paie")
                if a.get("notes") is not None:
                    if a["notes"].strip() != (cp.get("notes") or "").strip():
                        body["notes"] = a["notes"].strip()
                        dit.append("notes réécrites")
                if a.get("statut") is not None and a["statut"].strip() != (cp.get("statut") or ""):
                    body["statut"] = a["statut"].strip()[:800]
                    dit.append(f"statut → « {body['statut']} »" if body["statut"] else "statut retiré")
                if a.get("pause") is not None and bool(a["pause"]) != bool(cp.get("paused")):
                    body["paused"] = 1 if a["pause"] else 0
                    dit.append("EN PAUSE (ne publie plus)" if a["pause"] else "relancée")
                if body:
                    out.append({"texte": f"campagne « {cp['name']} » : " + ", ".join(dit),
                                "requetes": [{"m": "PUT", "url": f"/api/campaigns/{cp['id']}", "body": body}]})
            elif ty == "tache":
                t = (a.get("texte") or "").strip()[:300]
                if t:
                    out.append({"texte": f"todo : « {t} »",
                                "requetes": [{"m": "POST", "url": "/api/tasks", "body": {"text": t}}]})
        except (TypeError, ValueError):
            out.append({"texte": f"Action « {ty} » illisible", "requetes": [], "erreur": True})
    # Le monteur APPLIQUE tout seul (demande du 18/11) — sauf ce qui touche
    # a ce qui PART EN LIGNE : l'envoi auto vers Buffer et la pause d'une
    # campagne. Un montage se defait par « Annuler »; un post parti, non.
    for o in out:
        o["confirmer"] = any(
            any(k in (q.get("body") or {}) for k in ("auto_jour", "paused", "buffer_comptes",
                                                     "ig_handle"))
            for q in o.get("requetes") or [])
    return out


def ia_bloc(a, c):
    """Une action `texte_video` sur la frise de l'editeur -> {texte, editor}.

    Travaille sur la copie de la serie gardee par `ia_traduire` (meme objet
    d'une action a l'autre) : deux changements de texte dans le meme
    message s'empilent au lieu que le second efface le premier, parce que
    chaque PUT renvoie la frise ENTIERE (la route la remplace)."""
    ed = c.get("editor") or {}
    if not ed.get("actif"):
        return {"erreur": True, "texte": "La frise de l'éditeur est éteinte : "
                "change plutôt les textes de la catégorie"}
    blocs = ed.setdefault("blocs", [])
    slots = c["slots"]

    def cat(nom):
        return _trouver(nom, slots, lambda x: x["name"]) if nom else None

    vise = None
    ref = str(a.get("bloc") or "").strip()
    if ref:
        vise = next((b for b in blocs if b.get("id") == ref), None)
        if not vise and ref.isdigit() and 0 < int(ref) <= len(blocs):
            vise = blocs[int(ref) - 1]
        if not vise:
            vise = _trouver(ref, blocs, lambda b: b.get("texte") or "")
        if not vise:
            return {"erreur": True, "texte": f"Bloc de texte « {ref} » introuvable sur la frise"}
    if vise and a.get("supprimer"):
        blocs.remove(vise)
        return {"texte": f"texte « {vise['texte'][:60]} » retiré de la frise", "editor": ed}

    neuf = vise is None
    if neuf:
        if not str(a.get("texte") or "").strip():
            return {"erreur": True, "texte": "Nouveau texte sans contenu"}
        d = cat(a.get("de_categorie"))
        if not d:
            return {"erreur": True, "texte": f"Catégorie « {a.get('de_categorie') or '?'} » "
                    "introuvable pour poser le texte"}
        vise = {"id": uuid.uuid4().hex[:8], "texte": "",
                "debut": {"slot": d["id"], "off": 0.0}, "fin": {"slot": "", "off": 0.0},
                "text_y": None, "text_x": None, "caption_size": None,
                "caption_larg": None, "caption_lead": None, "style": None}
    dit = []
    if str(a.get("texte") or "").strip() and a["texte"].strip() != vise.get("texte"):
        if not neuf:
            dit.append(f"« {vise['texte'][:40]} » → « {a['texte'].strip()[:60]} »")
        vise["texte"] = a["texte"].strip()[:200]
    if a.get("de_categorie") and not neuf:
        d = cat(a["de_categorie"])
        if not d:
            return {"erreur": True, "texte": f"Catégorie « {a['de_categorie']} » introuvable"}
        if d["id"] != (vise.get("debut") or {}).get("slot"):
            vise["debut"] = {"slot": d["id"], "off": 0.0}
            dit.append(f"commence sur « {d['name']} »")
    if a.get("jusqua_categorie") is not None:
        j = str(a["jusqua_categorie"]).strip()
        if not j or _norme(j) in ("fin", "la fin", "end"):
            vise["fin"] = {"slot": "", "off": 0.0}
            dit.append("jusqu'à la fin")
        else:
            f = cat(j)
            if not f:
                return {"erreur": True, "texte": f"Catégorie « {j} » introuvable"}
            vise["fin"] = {"slot": f["id"], "off": 0.0}
            dit.append(f"s'arrête au début de « {f['name']} »")
    for cle, bord in (("decalage_debut", "debut"), ("decalage_fin", "fin")):
        if a.get(cle) is not None:
            off = round(max(-60.0, min(float(a[cle]), 60.0)), 3)
            vise.setdefault(bord, {"slot": "", "off": 0.0})["off"] = off
            dit.append(f"{'départ' if bord == 'debut' else 'fin'} décalé de {off:+g} s")
    if a.get("position_texte") in IA_BLOC_Y:
        vise["text_y"] = IA_BLOC_Y[a["position_texte"]]
        vise["text_x"] = None
        dit.append(f"en {a['position_texte']}")
    if a.get("taille_texte"):
        vise["caption_size"] = max(8, min(int(a["taille_texte"]), 300))
        dit.append(f"taille {vise['caption_size']}")
    if a.get("style_texte") in BLOC_STYLES:
        vise["style"] = a["style_texte"]
        dit.append(f"style {a['style_texte']}")
    if neuf:
        blocs.append(vise)
        par = {x["id"]: x["name"] for x in slots}
        return {"texte": f"nouveau texte « {vise['texte'][:60]} » sur « "
                f"{par.get(vise['debut']['slot'])} »" + (", " + ", ".join(dit) if dit else ""),
                "editor": ed}
    if not dit:
        return {}
    return {"texte": f"texte « {vise['texte'][:40]} » : " + ", ".join(dit), "editor": ed}


def ia_photo(series_ids, camp_ids):
    """Ce que les changements vont toucher, tel quel, pour « Annuler »."""
    ph = {"series": {}, "campagnes": {}}
    for cid in series_ids:
        p = serie_path(str(cid))
        if p:
            ph["series"][str(cid)] = (p / "serie.json").read_text(encoding="utf-8")
    for k in camp_ids:
        cp = plateau.campaign(int(k)) if str(k).isdigit() else None
        if cp:
            ph["campagnes"][str(k)] = {c: cp.get(c) or "" for c in IA_CAMP_COLS}
    pid = uuid.uuid4().hex[:12]
    with IA_LOCK:
        IA_PHOTOS[pid] = ph
        while len(IA_PHOTOS) > IA_PHOTOS_MAX:
            IA_PHOTOS.pop(next(iter(IA_PHOTOS)))
    return pid


def ia_annuler(pid):
    with IA_LOCK:
        ph = IA_PHOTOS.pop(pid, None)
    # La photo d'une seance du Monteur agent est sur DISQUE (monteur.py) :
    # elle doit survivre au redemarrage qui suit un changement de code.
    f = monteur.PHOTOS / f"{pid}.json" if re.match(r"^[0-9a-f]{12}$", str(pid)) else None
    if not ph and f and f.is_file():
        try:
            ph = json.loads(f.read_text("utf-8"))
            f.unlink()
        except (OSError, ValueError):
            ph = None
    if not ph:
        return False
    for cid, txt in ph["series"].items():
        p = serie_path(cid)
        if p:
            tmp = p / "serie.json.tmp"
            tmp.write_text(txt, encoding="utf-8")
            os.replace(str(tmp), str(p / "serie.json"))
    for k, cols in ph["campagnes"].items():
        old = plateau.campaign(int(k))
        plateau.update_campaign(int(k), cols)
        if old and old.get("name") != cols.get("name"):
            renommer_musiques(old, cols.get("name") or "")
    return True

TRANCHE_MEDIA = 2 * 1024 * 1024     # octets rendus par demande ouverte d'une video
ECRITURE_MEDIA_S = 15                # un lecteur qui ne lit plus libere la connexion


class Handler(BaseHTTPRequestHandler):
    # UNE CONNEXION BLOQUEE NE DOIT PAS RESTER BLOQUEE (25/11, « quand
    # j'ouvre le preview ça load pas et ça freeze tout le plateau »). Un
    # navigateur qui lit une video demande « bytes=N- » puis cesse de
    # lire : sans delai, le fil du serveur restait suspendu dans `write`
    # pour toujours et la connexion avec lui. Safari n'en ouvre que six
    # par adresse — six videos ouvertes, et plus AUCUNE requete de la page
    # ne passait. 120 s par operation : un televersement lent avance,
    # chaque lecture de 256 Ko repart le compteur.
    timeout = 120
    server_version = "Remixer"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # silence: le terminal reste lisible

    # --- helpers de reponse ---

    def send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_err(self, msg, status=400):
        self.send_json({"error": msg}, status)

    def porte(self):
        """QUI A LE DROIT DE PARLER AU PLATEAU (audit du 22/11). Le serveur
        n'ecoute que sur 127.0.0.1, mais ca ne suffit pas : n'importe quelle
        page web ouverte dans le navigateur peut lui ENVOYER des requetes.
        Deux attaques, deux gardes, pour TOUTES les routes :

        - un site qui poste en douce (« CSRF ») — et le plateau sait
          supprimer une serie, publier sur Buffer, ou faire ECRIRE DU CODE a
          Claude (« Mes fonctionnalites ») : le navigateur signe toute
          requete venue d'ailleurs par `Origin` ou `Sec-Fetch-Site`, et on
          refuse ce qui ne vient pas de notre propre page ;
        - un nom de domaine qui se fait passer pour 127.0.0.1 (« DNS
          rebinding ») et LIT alors les reponses, mots de passe des comptes
          compris : la requete arrive avec SON nom dans `Host`, on n'accepte
          que le notre.

        Un script local (curl, le lanceur) n'envoie ni l'un ni l'autre et
        passe. -> False si la reponse (403) est deja partie."""
        port = self.server.server_address[1]
        hotes = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if port == 80:
            hotes |= {"127.0.0.1", "localhost", "[::1]"}
        hote = (self.headers.get("Host") or "").strip().lower()
        origine = (self.headers.get("Origin") or "").strip().lower()
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        chemin = urlparse(self.path).path
        sensible = self.command != "GET" or chemin.startswith(("/api/", "/media/"))
        if (hote not in hotes
                or (origine and origine not in {"http://" + h for h in hotes})
                or (sensible and site == "cross-site")):
            self.send_err("Requête refusée : elle ne vient pas du plateau", 403)
            return False
        return True

    def recevoir(self, dest):
        """Le corps brut de la requete EST le fichier: l'ecrit dans `dest`
        par blocs, via un .part. -> message d'erreur, ou "" si c'est bon."""
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return "Fichier vide"
        part = Path(str(dest) + ".part")
        try:
            with open(part, "wb") as f:
                reste = n
                while reste > 0:
                    self._corps_lu = True
                    bloc = self.rfile.read(min(1024 * 1024, reste))
                    if not bloc:
                        raise IOError("transfert interrompu")
                    f.write(bloc)
                    reste -= len(bloc)
            os.replace(str(part), str(dest))
        except Exception as e:                                  # noqa: BLE001
            part.unlink(missing_ok=True)
            return f"Envoi échoué : {e}"
        return ""

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        self._corps_lu = True
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    def vider_corps(self):
        """Jette le corps qu'aucun gestionnaire n'a lu.

        PIEGE DEJA PAYE. Un gestionnaire qui repond sans lire le corps de
        la requete laisse ses octets dans la socket. La connexion est
        gardee ouverte (keep-alive), alors ces octets se collent DEVANT
        la requete suivante: le serveur lit « {}GET /api/... » et repond
        501 « Unsupported method ». L'erreur apparait sur une requete
        parfaitement valide, plusieurs secondes plus tard, et ne
        ressemble en rien a sa cause — d'ou une « Erreur 501 » sur la
        page Prospection mise sur le compte d'un redemarrage.

        Vide donc ici, en sortie de do_POST / do_PUT / do_DELETE, et
        seulement si personne n'a lu: les televersements lisent le flux
        par morceaux et posent `_corps_lu` eux-memes."""
        if getattr(self, "_corps_lu", False):
            return
        n = int(self.headers.get("Content-Length") or 0)
        reste = n
        while reste > 0:
            bloc = self.rfile.read(min(65536, reste))
            if not bloc:
                break
            reste -= len(bloc)

    def introuvable(self, titre, phrase):
        """Un fichier qui manque, ouvert DIRECTEMENT dans le navigateur (un
        lien « Télécharger », « Voir ») : une page lisible avec un retour au
        plateau, au lieu du JSON brut « Fichier introuvable » (vu chez un
        etudiant le 28/11). Une requete de la page (fetch) garde le JSON."""
        if "text/html" not in (self.headers.get("Accept") or ""):
            return self.send_err(titre, 404)
        corps = (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                 f"<title>{html.escape(titre)}</title><body style='font-family:-apple-system,sans-serif;"
                 f"max-width:520px;margin:12vh auto;padding:0 20px;color:#171227'>"
                 f"<h2>{html.escape(titre)}</h2><p>{html.escape(phrase)}</p>"
                 f"<p><a href='/' style='color:#5b21b6;font-weight:600'>Revenir au plateau</a></p>").encode()
        self.send_response(404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)

    def send_file(self, path, download=False):
        """Sert un fichier, avec support des requetes Range (lecture video)."""
        path = Path(path)
        if not path.exists() or not path.is_file():
            return self.send_err("Fichier introuvable", 404)

        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        start, end = 0, size - 1
        status = 200

        rng = self.headers.get("Range")
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1:
                    start = int(g1)
                    end = int(g2) if g2 else size - 1
                elif g2:                       # suffixe: bytes=-500
                    start = max(0, size - int(g2))
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
                # Une demande ouverte (« bytes=N- ») sur une video : on en
                # rend une TRANCHE, le lecteur demande la suite tout seul.
                # Rendre les 40 Mo d'un coup gardait la connexion occupee
                # tant que le lecteur ne les avait pas lus — c'est-a-dire
                # jamais, s'il est en pause (voir `timeout` plus haut).
                if not g2 and ctype.startswith(("video/", "audio/")):
                    end = min(end, start + TRANCHE_MEDIA - 1)

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        # Sans en-tete de cache, le navigateur applique sa propre heuristique
        # et resservait index.html depuis son cache: on modifiait
        # l'interface, on rechargeait, et rien ne changeait a l'ecran.
        # Les fonds sont dans le lot: remplacer une image en gardant son nom
        # doit se voir tout de suite. Les videos, elles, gardent le cache —
        # ce sont des dizaines de Mo.
        if path.suffix.lower() in (".html", ".css", ".js") \
                or within(FONDS_DIR, path):
            self.send_header("Cache-Control", "no-store, must-revalidate")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{path.name}"')
        self.end_headers()

        # Un lecteur en pause cesse de lire : apres 15 s sans avancer, on
        # lache la connexion (le navigateur la redemande s'il en a besoin)
        # au lieu d'occuper l'une des six que Safari s'autorise.
        try:
            self.connection.settimeout(ECRITURE_MEDIA_S)
        except OSError:
            pass
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
                    self.close_connection = True
                    return
                remaining -= len(chunk)
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass


    # --- routage ---

    def do_GET(self):
        if not self.porte():
            return
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        if p == "/outils":
            return self.send_file(WEB_DIR / "outils.html")
        if p.startswith("/api/outils/"):
            return outils.route(self, "GET", p, q)
        # Une seule garde pour TOUTES les routes de l'atelier, plutot
        # qu'une par route: sans `template.py`, elles n'existent pas.
        if tpl is None and (p.startswith("/api/templates")
                            or p.startswith("/media/tplapercu")
                            or p.startswith("/media/template")):
            return self.send_err("Les templates ne sont pas dans cette version", 404)
        # Niveau campagne. Monte en tete du bloc d'egalite: le motif
        # ^/api/series/([^/]+)$ plus bas avalerait tout segment unique.
        # Les campagnes qu'on monte encore. A part de /api/campaigns pour
        # la meme raison que le filtre est en SQL: rien de ce qui n'a pas
        # commence ne doit traverser la vue d'ensemble.
        # TEMPLATES. Rien a voir avec le UGC: aucun de ces chemins ne
        # touche `series/`, donc rien n'apparait dans la barre laterale,
        # le graphe, la file, les objectifs ni Buffer.
        if p == "/api/templates":
            return self.send_json({"items": tpl.lister(),
                                   "ocr": tpl.ocr_disponible()})

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)$", p)
        if m:
            t = tpl.charger(m.group(1))
            if not t:
                return self.send_err("Template introuvable", 404)
            t["rendus"] = tpl.rendus(m.group(1))
            return self.send_json(t)

        if p == "/api/onboarding":
            cs = plateau.campaigns("onbo")
            for c in cs:
                c["brief_n"] = _brief_n(c)
                c.pop("brief_json", None)
            return self.send_json(cs)

        if p == "/api/campaigns":
            cs = plateau.campaigns()
            for c in cs:
                c["target"] = plateau.target_of(c)
                c["posted_today"] = plateau.posted_today(c["id"])
                # Juste de quoi allumer la pastille de l'onglet. Le brief
                # lui-meme se demande a /api/campaigns/<id>/brief.
                c["brief_n"] = _brief_n(c)
                c.pop("brief_json", None)
                c["pay"] = plateau.next_payment(c)
                c["per_video"] = plateau.per_video_amount(c)
                # Relu a chaque appel, jamais mis en cache: une musique
                # deposee doit apparaitre sans redemarrage, comme fonds/.
                # Cree au passage: le dossier doit EXISTER dans le Finder
                # pour qu'on puisse y deposer un fichier sans etre passe
                # par l'app d'abord.
                d = musique_dir(c, creer=True)
                c["music"] = [Path(f).name
                              for f in remixer.list_media(d, remixer.AUDIO_EXTS)] if d else []
                c["music_dir"] = str(d) if d else ""
            return self.send_json(cs)

        # Etat Buffer de chaque campagne: son compte Instagram est-il
        # connecte a Buffer ? A part de /api/campaigns: il interroge Buffer
        # (liste gardee 5 min), la liste des campagnes ne doit pas en
        # dependre pour s'afficher.
        m = re.match(r"^/api/series/([^/]+)/auto$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            key = publisher.load_config().get("buffer_api_key")
            # `?frais=1` force la relecture de la liste des comptes. Elle
            # est en cache 6 h — un compte branche chez Buffer a l'instant
            # n'apparaitrait pas avant ce soir, et on chercherait pourquoi.
            if "frais" in q:
                canaux_buffer(frais=True)
            choisis = {ch["id"] for ch in comptes_serie(cid, c)}
            noms_camp = {x["id"]: x["name"] for x in plateau.campaigns()}
            comptes = []
            # Les comptes en publication DIRECTE d'abord : ce sont eux qui
            # publient, meme s'ils figurent aussi dans Buffer.
            directs = [canal_direct(n) for n in instagram.directs()]
            pris = {d["name"] for d in directs if d}
            for ch in [d for d in directs if d] + [x for x in canaux_buffer()
                                                   if _pseudo(x.get("name")) not in pris]:
                e = auto_etat(f"{cid}|{ch['id']}")
                attente = None
                if ch["id"] in choisis:
                    # DEDUIT du journal du jour, comme `auto_tour_serie` :
                    # ouvrir l'onglet ne coute plus un appel. « Revérifier »
                    # (`?frais`) demande le vrai chiffre a Buffer.
                    attente = (file_en_attente(key, ch["id"]) if "frais" in q
                               else file_deduite(ch["id"]))
                cam = campagne_du_canal(ch["id"])
                comptes.append({"id": ch["id"], "handle": _pseudo(ch.get("name")),
                                "direct": bool(ch.get("direct")),
                                "campagne": noms_camp.get(cam, ""),
                                "choisi": ch["id"] in choisis,
                                "envoyees": e.get("envoyees", 0),
                                "en_cours": bool(e.get("en_cours")),
                                "erreur": e.get("erreur") or "",
                                "attente": e.get("attente") or "",
                                "en_attente": attente})
            reste_q, limite_q, reset_q = publisher.budget()
            pas_p = int(c.get("auto_pas") or 0)
            plaf_p = int(c.get("auto_plafond") or 0)
            dem = c.get("auto_demain") if isinstance(c.get("auto_demain"), dict) else None
            return self.send_json({
                "appels_jour": publisher.appels_par_jour().get(
                    time.strftime("%Y-%m-%d"), 0),
                "palier": ({"pas": pas_p, "plafond": plaf_p}
                           if pas_p > 0 and plaf_p > 0 else None),
                "budget": {"reste": reste_q, "limite": limite_q,
                           "reset": reset_q,
                           "heure": publisher.appels_derniere_heure()},
                # La fenetre PROPRE a la serie quand elle en a une (Buzzy :
                # 6 h - 20 h) : l'onglet affichait 4 h - 21 h pour tout le monde.
                "fenetre": [max(AUTO_DEBUT_H, int(c.get("auto_debut_h") or AUTO_DEBUT_H)),
                            min(AUTO_FIN_H, int(c.get("auto_fin_h") or AUTO_FIN_H))],
                "auto_jour": int(c.get("auto_jour") or 0),
                "demain": int(dem["n"]) if dem else None,
                "bloque": auto_bloquant(cid, c),
                "legendes": len([d for d in c.get("descriptions", []) if d.strip()]),
                "comptes": comptes})

        # LES STATS INSTAGRAM (instagram.py). La cle d'un compte ne sort
        # jamais d'ici : ces routes ne rendent que des chiffres.
        if p == "/api/instagram":
            return self.send_json({"comptes": instagram.comptes(), "etat": instagram.etat()})
        if p == "/api/instagram/stats":
            nom = (q.get("compte") or [""])[0]
            cam = (q.get("campagne") or [""])[0]
            if cam.isdigit():
                nom = (plateau.campaign(int(cam)) or {}).get("ig_handle") or ""
            if not instagram.pseudo(nom):
                return self.send_json({"compte": "", "branche": False})
            return self.send_json(dict(ig_fiche(nom), etat=instagram.etat()))

        if p == "/api/campaigns/buffer":
            frais = "frais" in q
            chans = canaux_buffer(frais=frais)
            res = {}
            for c in plateau.campaigns():
                ch = canal_campagne(c["id"])
                res[c["id"]] = {"handle": _pseudo(c.get("ig_handle")),
                                "connecte": bool(ch)}
            return self.send_json({"campagnes": res,
                                   "comptes": [_pseudo(ch.get("name")) for ch in chans],
                                   "erreur": _CANAUX["erreur"]})

        if p == "/api/prospects":
            items = plateau.prospects((q.get("statut") or [None])[0])
            for it in items:
                if not it.get("message"):
                    it["message"] = brouillon(it)
            return self.send_json({
                "items": items,
                "compte": plateau.compter_prospects(),
                "dernier": _REDDIT["dernier"],
                "erreur": _REDDIT["erreur"],
                "seuils": {"simple": SEUIL_SIMPLE, "parle": SEUIL_PARLE}})

        if p == "/api/videos":
            return self.send_json(plateau.videos())

        if p == "/api/tasks":
            return self.send_json(plateau.tasks())

        if p == "/api/ideas":
            return self.send_json({"sections": plateau.IDEA_SECTIONS,
                                   "labels": plateau.IDEA_LABELS,
                                   "items": plateau.ideas()})

        if p == "/api/checkpath":
            raw = (q.get("p") or [""])[0].strip()
            return self.send_json({"exists": bool(raw) and Path(
                os.path.expanduser(raw)).exists()})

        if p == "/api/queue":
            return self.send_json(queue_snapshot())

        if p == "/api/outputs":
            return self.send_json(all_outputs())

        if p == "/api/publish/config":
            return self.send_json(publisher.status())

        if p == "/api/publish/liens":
            return self.send_json(publi_liens())

        if p == "/api/publish/channels":
            # Par le cache : cette route etait le seul affichage qui
            # appelait Buffer a chaque fois.
            chans = canaux_buffer(frais="frais" in q)
            if not chans and _CANAUX.get("erreur"):
                return self.send_err(_CANAUX["erreur"], 400)
            return self.send_json({"channels": chans})

        if p == "/" or p == "/index.html":
            return self.send_file(WEB_DIR / "index.html")

        if p == "/api/state":
            try:
                sync_all_outputs()
            except Exception:                                   # noqa: BLE001
                pass
            ok, dt, msg = remixer.tools_available()
            return self.send_json({"ffmpeg": ok, "drawtext": dt, "message": msg,
                                   "font": remixer.captions.font_name(),
                                   "fonts": remixer.captions.available_fonts(),
                                   "series": list_series(),
                                   "templates": tpl is not None,
                                   "aides": aides_vues(),
                                   # Les stats Instagram ne se montrent, dans
                                   # une copie INSTALLEE, qu'a qui a deja un
                                   # compte branche : le 25/11 elles n'ont
                                   # jamais tourne contre le vrai Instagram,
                                   # et « Brancher » demande de creer une app
                                   # chez Meta. Rien a expliquer a quelqu'un
                                   # qui ne peut pas encore s'en servir.
                                   "instagram": (not INSTALLEE) or bool(instagram.branches()),
                                   # Contenu, Prospection et Onboarding sont
                                   # les outils de Tilio, pas ceux d'un
                                   # etudiant (02/12) : caches dans une copie
                                   # installee, le code et les routes restent.
                                   "perso": not INSTALLEE,
                                   "defaults": remixer.DEFAULT_SETTINGS})

        if p == "/secours":
            # LA PAGE DE SECOURS (21/11) : servie par le serveur seul, sans
            # web/index.html — si une fonctionnalite construite a casse
            # l'interface, c'est d'ici qu'on l'annule.
            lst = fonctionnalites.liste()
            der = html.escape(lst[-1]["demande"][:200]) if lst else ""
            page = f"""<!doctype html><meta charset="utf-8"><title>Le plateau — secours</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<body style="font:16px/1.5 -apple-system,Segoe UI,sans-serif;max-width:560px;margin:60px auto;padding:0 16px;color:#171227">
<h1 style="font-size:24px">Le plateau — secours</h1>
{f'<p>Dernière fonctionnalité ajoutée : <b>{der}</b></p><button id="a" style="font:inherit;padding:10px 16px;border-radius:9px;border:0;background:#5b21b6;color:#fff;cursor:pointer">Annuler la dernière fonctionnalité</button>' if lst else '<p>Aucune fonctionnalité ajoutée.</p>'}
<p id="m" style="color:#5b5470"></p><p><a href="/">Retour à l'app</a></p>
<script>
const a=document.getElementById('a'), m=document.getElementById('m');
if(a) a.onclick=async()=>{{a.disabled=true;m.textContent='Annulation…';
  const r=await fetch('/api/app/fonctionnalites/annuler',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:'{{}}'}});
  const j=await r.json(); if(!r.ok){{m.textContent=j.error;a.disabled=false;return;}}
  m.textContent='Annulée. Redémarrage…';
  await fetch('/api/app/redemarrer',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:'{{}}'}});
  for(let i=0;i<90;i++){{await new Promise(r=>setTimeout(r,1000));try{{await fetch('/api/state');location.href='/';return;}}catch(e){{}}}}
}};
</script></body>"""
            corps = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corps)
            return

        if p == "/api/app":
            # ?frais : le panneau OUVERT a la main redemande au site s'il y a
            # une mise a jour (sinon le cache d'une heure la cachait a qui
            # venait justement voir).
            if "frais" in parse_qs(urlparse(self.path).query, keep_blank_values=True):
                maj.verifier(forcer=True)
            return self.send_json(app_etat())

        if p == "/api/telephone":
            return self.send_json(tel_etat())
        if p == "/api/telephone/qr.png":
            e = tel_etat()
            png = telephone.qr_png(e["lien"]) if e["actif"] and e["lien"] else None
            if not png:
                return self.send_err("Pas de QR", 404)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)
            return

        if p == "/api/acces":
            # Les codes d'acces n'existent que dans le plateau de celui qui
            # DONNE l'app : une copie installee n'a ni acces.txt ni raison
            # d'en avoir — refuse meme si quelqu'un en posait un.
            if INSTALLEE:
                return self.send_err("Not found", 404)
            if not acces_conf():
                return self.send_json({"branche": False, "codes": []})
            try:
                r = acces_appel("liste")
            except ValueError as e:
                return self.send_json({"branche": True, "codes": [], "erreur": str(e)})
            return self.send_json({"branche": True, "codes": r.get("codes", [])})

        # L'IA. Rien ici n'appelle Claude: l'etat, la prochaine etape et la
        # qualite se calculent sur la machine.
        if p == "/api/ia":
            ok, raison = ia.disponible()
            return self.send_json({"ok": ok, "raison": raison})

        m = re.match(r"^/api/ia/jobs/([a-f0-9]+)$", p)
        if m:
            with IA_LOCK:
                j = IA_JOBS.get(m.group(1))
                return self.send_json(dict(j)) if j else self.send_err("Tâche introuvable", 404)

        if p == "/api/ia/etape":
            return self.send_json({"etape": ia_etape(
                (q.get("campaign") or [""])[0] or None, (q.get("serie") or [""])[0] or None)})

        m = re.match(r"^/api/series/([^/]+)/qualite$", p)
        if m:
            r = qualite_serie(m.group(1))
            return self.send_json(r) if r is not None else self.send_err("Série introuvable", 404)

        m = re.match(r"^/media/contrat/([^/]+)$", p)
        if m:
            f = CONTRATS_DIR / safe_filename(unquote(m.group(1)))
            return (self.send_file(f) if f.is_file() and within(CONTRATS_DIR, f)
                    else self.send_err("Contrat introuvable", 404))

        # Une image auto (`images_auto.py`).
        m = re.match(r"^/media/imgauto/([A-Za-z0-9_-]+)/([A-Za-z0-9._-]+\.png)$", p)
        if m:
            f = SERIES_DIR / m.group(1) / images_auto.DOSSIER / m.group(2)
            return self.send_file(f) if f.is_file() and within(SERIES_DIR / m.group(1), f) \
                else self.send_err("Image introuvable", 404)

        # L'exemple d'un ANCIEN format (la carte « Formats déjà utilisés »).
        m = re.match(r"^/media/format/([A-Za-z0-9_-]+)/([0-9a-f]{10})/(exemple\.[a-z0-9]{2,4}|vignette\.jpg)$", p)
        if m:
            f = formats_dir(m.group(1)) / m.group(2) / m.group(3)
            return self.send_file(f) if f.is_file() else self.send_err("Vidéo introuvable", 404)

        m = re.match(r"^/media/exemple/([A-Za-z0-9_-]+)/(plan-\d+\.(?:jpg|mp4)|calque-\d+(?:-nous)?\.png|exemple\.[a-z0-9]{2,4})$", p)
        if m:
            f = exemple_dir(m.group(1)) / m.group(2)
            return self.send_file(f) if f.is_file() else self.send_err("Image introuvable", 404)

        # L'EDITEUR. Avant le motif ^/api/series/([^/]+)$ par habitude,
        # meme si `[^/]+` ne peut pas avaler un segment supplementaire.
        m = re.match(r"^/api/series/([^/]+)/editor/tirage$", p)
        if m:
            t = editeur_tirage(m.group(1))
            return self.send_json(t) if t else self.send_err("Série introuvable", 404)

        m = re.match(r"^/api/series/([^/]+)/editor/cadre$", p)
        if m:
            try:
                t = float((q.get("t") or ["0"])[0])
            except ValueError:
                t = 0.0
            f = editeur_cadre(m.group(1), (q.get("slot") or [""])[0],
                              safe_filename((q.get("clip") or [""])[0]), t)
            if not f:
                return self.send_err("Pas d'image pour ce clip", 404)
            return self.send_file(f)

        m = re.match(r"^/api/series/([^/]+)/editor/clip$", p)
        if m:
            f = editeur_clip(m.group(1), (q.get("slot") or [""])[0],
                             safe_filename((q.get("clip") or [""])[0]))
            return self.send_file(f) if f else self.send_err("Clip introuvable", 404)

        m = re.match(r"^/media/voix/([A-Za-z0-9_-]+)/(.+)$", p)
        if m:
            d = voix_dir(m.group(1))
            f = d / safe_filename(unquote(m.group(2)))
            if not within(d, f) or not f.is_file():
                return self.send_err("Son introuvable", 404)
            return self.send_file(f)

        m = re.match(r"^/media/editeur/([A-Za-z0-9_-]+)/(.+)$", p)
        if m:
            d = editeur_dir(m.group(1))
            f = d / safe_filename(unquote(m.group(2)))
            if not within(d, f) or not f.exists():
                return self.send_err("Image introuvable", 404)
            return self.send_file(f)

        m = re.match(r"^/api/series/([^/]+)$", p)
        if m:
            c = serie_detail(m.group(1))
            return self.send_json(c) if c else self.send_err("Série introuvable", 404)

        # Le brief ENTIER, et seulement quand on le demande. Il ne voyage
        # pas dans /api/campaigns: cette liste est relue a chaque
        # rafraichissement, et trois pages Notion dedans pesent plus que
        # tout le reste reuni.
        m = re.match(r"^/api/campaigns/(\d+)/brief$", p)
        if m:
            c = plateau.campaign(int(m.group(1)))
            if not c:
                return self.send_err("Campagne introuvable", 404)
            return self.send_json(brief_lu(c))

        m = re.match(r"^/api/campaigns/(\d+)$", p)
        if m:
            c = plateau.campaign(int(m.group(1)))
            if not c:
                return self.send_err("Campagne introuvable", 404)
            c["brief_n"] = _brief_n(c)      # la fiche n'a pas besoin du texte
            c.pop("brief_json", None)
            return self.send_json(c)

        m = re.match(r"^/api/jobs/([a-f0-9]+)$", p)
        if m:
            with JOBS_LOCK:
                j = JOBS.get(m.group(1))
                return self.send_json(dict(j)) if j else self.send_err("Job introuvable", 404)

        # Explorateur de dossiers (lecture seule) pour lier un dossier source.
        if p == "/api/browse":
            raw = (q.get("path") or [""])[0]
            path = real_dir(raw) if raw else str(Path.home())
            if not path:
                return self.send_err(f"Dossier introuvable ou illisible : {raw}", 404)
            parent = str(Path(path).parent)
            return self.send_json({
                "path": path,
                "parent": parent if parent != path else None,
                "shortcuts": home_shortcuts(),
                "folders": remixer.scan_subfolders(path),
                "clips": len(remixer.list_media(path, remixer.VIDEO_EXTS)),
                "audio": len(remixer.list_media(path, remixer.AUDIO_EXTS)),
            })

        if p == "/api/fonds":
            return self.send_json({"fonds": list_fonds()})

        m = re.match(r"^/fonds/(.+)$", p)
        if m:
            f = FONDS_DIR / safe_filename(unquote(m.group(1)))
            # `within` en plus du nettoyage du nom: deux verrous valent
            # mieux qu'un sur une route qui sert des fichiers du disque.
            if not f.exists() or not within(FONDS_DIR, f) \
                    or f.suffix.lower() not in FOND_EXTS:
                return self.send_err("Fond introuvable", 404)
            return self.send_file(f)

        # /media/<cid>/<kind>/<name>   kind = output | thumb | clip | music
        m = re.match(r"^/avatars/(.+)$", p)
        if m:
            f = AVATARS_DIR / safe_filename(unquote(m.group(1)))
            if not f.exists() or not within(AVATARS_DIR, f):
                return self.send_err("Image introuvable", 404)
            return self.send_file(f)

        # Ecoute d'une musique du pot commun, pour verifier ce qu'on a
        # depose avant de lancer un lot de generations.
        m = re.match(r"^/musiques/(\d+)/(.+)$", p)
        if m:
            d = musique_dir(m.group(1))
            f = d / safe_filename(unquote(m.group(2))) if d else None
            if not f or not f.exists() or not within(d, f):
                return self.send_err("Musique introuvable", 404)
            return self.send_file(f)

        # Les montages d'un template. Servis a part de /media/<serie>/...:
        # un template n'est pas une serie et son dossier n'est pas sous
        # `series/` — c'est toute la raison d'etre de cette separation.
        # Les images de l'apercu d'un template: le cadre du reel et le
        # texte dessine. Meme dossier, servi en lecture seule.
        m = re.match(r"^/media/tplapercu/([A-Za-z0-9_-]+)/(.+)$", p)
        if m:
            tid, nom = m.group(1), unquote(m.group(2))
            d = tpl.chemin_template(tid) / tpl.APERCU
            f = d / safe_filename(nom)
            if not within(d, f) or not f.exists():
                return self.send_err("Image introuvable", 404)
            return self.send_file(f)

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/cadre$", p)
        if m:
            try:
                i = int((q.get("plan") or ["0"])[0])
            except ValueError:
                return self.send_err("Plan invalide", 400)
            f = tpl.cadre_plan(m.group(1), i)
            if not f:
                return self.send_err("Pas d'image pour ce plan", 404)
            return self.send_file(Path(f))

        m = re.match(r"^/media/template/([A-Za-z0-9_-]+)/(.+)$", p)
        if m:
            tid, nom = m.group(1), unquote(m.group(2))
            d = tpl.chemin_template(tid) / "rendus"
            f = d / safe_filename(nom)
            if not within(d, f) or not f.exists():
                return self.send_err("Vidéo introuvable", 404)
            return self.send_file(f, download=("dl" in q))

        # La copie de travail d'un clip et sa pellicule (outil de coupe).
        m = re.match(r"^/media/apercu/([0-9a-f]{16}\.(?:mp4|jpg))$", p)
        if m:
            return self.send_file(APERCUS_DIR / m.group(1))

        # Une IMAGE jointe a « Precisions pour le monteur » (voir
        # `precision_image`), pour la revoir dans le fil.
        m = re.match(r"^/media/precision/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+\.jpg)$", p)
        if m and SAFE_ID.match(m.group(1)):
            f = SERIES_DIR / m.group(1) / PRECISIONS / m.group(2)
            return self.send_file(f) if f.is_file() else self.send_err("Image introuvable", 404)

        # L'essai monte par le Monteur (monteur.py), pour le voir dans le fil.
        m = re.match(r"^/media/essai/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+\.mp4)$", p)
        if m and SAFE_ID.match(m.group(1)):
            f = monteur.ESSAIS / m.group(1) / m.group(2)
            return self.send_file(f) if f.is_file() else self.send_err("Essai introuvable", 404)

        m = re.match(r"^/media/([^/]+)/([a-z]+)/(.+)$", p)
        if m:
            cid, kind, name = m.group(1), m.group(2), unquote(m.group(3))
            base = serie_path(cid)
            if not base:
                return self.send_err("Série introuvable", 404)
            if kind == "output":
                # Les sorties vivent hors du dossier de serie
                # (output/<Serie>/): on valide contre CE dossier.
                od = Path(remixer.output_dir(base, load_serie(cid)))
                target = od / safe_filename(name)
                if not within(od, target):
                    return self.send_err("Chemin refusé", 403)
                if not target.is_file():
                    # (28/11, un etudiant sur « Fichier introuvable » en
                    # cliquant une video) : `output_dir` est un chemin ECRIT
                    # dans serie.json — une serie renommee, dupliquee ou dont
                    # le dossier a bouge pointe ailleurs que ses videos. On
                    # cherche la video par son nom dans les sorties du plateau.
                    autre = sortie_retrouver(cid, safe_filename(name))
                    if autre:
                        return self.send_file(autre, download=("dl" in q))
                    print(f"[introuvable] {p} -> {target}", flush=True)
                    return self.introuvable("Cette vidéo n'est plus sur l'ordinateur",
                                            "Elle a été supprimée ou déplacée. Reviens au plateau : "
                                            "la liste des vidéos se met à jour toute seule.")
                return self.send_file(target, download=("dl" in q))
            elif kind == "thumb":
                target = base / "thumbs" / safe_filename(name)
                # Les clips lus dans un dossier lié n'ont pas de vignette
                # pré-générée: on la fabrique a la demande, une seule fois.
                if not target.exists():
                    src = find_source_clip(cid, safe_filename(name)[:-4])
                    if src:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        remixer.make_thumbnail(src, str(target))
            elif kind == "music":
                target = base / "music" / safe_filename(name)
            elif kind == "clip":
                sid = (q.get("slot") or [""])[0]
                if not SAFE_ID.match(sid or ""):
                    return self.send_err("Catégorie invalide", 400)
                cc = load_serie(cid) or {"slots": []}
                slot = next((s for s in cc["slots"] if s["id"] == sid), None)
                if slot and slot.get("path"):
                    # Dossier lié: on ne sert que les fichiers reellement
                    # listes par le moteur, pas un chemin construit a la main.
                    target = Path(slot["path"]) / safe_filename(name)
                    if str(target) not in remixer.slot_clips_all(base, slot):
                        return self.send_err("Fichier introuvable", 404)
                    return self.send_file(target, download=("dl" in q))
                target = base / "slots" / sid / safe_filename(name)
            else:
                return self.send_err("Type inconnu", 400)
            if not within(base, target):
                return self.send_err("Chemin refusé", 403)
            return self.send_file(target, download=("dl" in q))

        return self.send_err("Not found", 404)

    def do_POST(self):
        self._corps_lu = False
        try:
            if self.porte():
                self._post()
        finally:
            self.vider_corps()

    def _post(self):
        u = urlparse(self.path)
        p = u.path
        if p.startswith("/api/outils/"):
            return outils.route(self, "POST", p, {})
        # Une seule garde pour TOUTES les routes de l'atelier, plutot
        # qu'une par route: sans `template.py`, elles n'existent pas.
        if tpl is None and (p.startswith("/api/templates")
                            or p.startswith("/media/tplapercu")
                            or p.startswith("/media/template")):
            return self.send_err("Les templates ne sont pas dans cette version", 404)
        if p == "/api/campaigns":
            try:
                cid = plateau.create_campaign(self.body_json())
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"id": cid}, 201)

        # ---- L'IA ----
        if p == "/api/ia/exemple":
            qs = parse_qs(u.query)
            nom = safe_filename((qs.get("name") or [""])[0]) or "exemple.mp4"
            if Path(nom).suffix.lower() not in remixer.VIDEO_EXTS:
                return self.send_err("Ce n'est pas une vidéo", 415)
            EXEMPLES_DIR.mkdir(exist_ok=True)
            dest = EXEMPLES_DIR / f"{uuid.uuid4().hex[:8]}-{nom}"
            err = self.recevoir(dest)
            if err:
                return self.send_err(err, 500)
            if ia.duree(dest) <= 0:
                dest.unlink(missing_ok=True)
                return self.send_err(f"« {nom} » n'est pas une vidéo lisible", 415)
            return self.send_json({"fichier": dest.name})

        # Le CONTRAT, a cote du brief: le fichier reste (il sera attache
        # a la campagne), son texte part a Claude avec le brief.
        if p == "/api/ia/contrat":
            qs = parse_qs(u.query)
            nom = safe_filename((qs.get("name") or [""])[0]) or "contrat.pdf"
            if Path(nom).suffix.lower() not in brief.CONTRAT_EXTS:
                return self.send_err("Dépose un PDF ou un document Word", 415)
            CONTRATS_DIR.mkdir(exist_ok=True)
            dest = CONTRATS_DIR / f"{uuid.uuid4().hex[:8]}-{nom}"
            err = self.recevoir(dest)
            if err:
                return self.send_err(err, 500)
            try:
                txt = brief.lire_contrat(dest)
            except brief.BriefError as e:
                dest.unlink(missing_ok=True)
                return self.send_err(str(e), 415)
            if not txt:
                dest.unlink(missing_ok=True)
                return self.send_err(f"Aucun texte dans « {nom} » (un scan ?) — colle-le dans le brief", 415)
            return self.send_json({"fichier": dest.name, "mots": len(txt.split())})

        if p == "/api/ia/exemple/lien":
            url = str(self.body_json().get("url") or "").strip()
            if not re.match(r"^https?://[^\s/]+\.[^\s]+$", url):
                return self.send_err("Colle un lien Instagram, TikTok ou YouTube", 400)
            if re.match(r"^https?://(localhost|127\.|0\.|10\.|192\.168\.|\[)", url, re.I):
                return self.send_err("Lien refusé", 400)
            if not ytdlp():
                return self.send_err("Pour coller un lien, installe yt-dlp : ouvre le Terminal "
                                     "et tape « brew install yt-dlp ». Sinon, dépose la vidéo.", 503)
            return self.send_json({"job": ia_lancer(
                lambda progres: {"fichier": telecharger_exemple(url, progres)})}, 202)

        if p == "/api/ia/proposer":
            d = self.body_json()
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            # La video exemple est FACULTATIVE: on monte souvent la campagne
            # sur le brief, et l'exemple arrive apres (« Ajouter la vidéo
            # exemple » sur la serie, `/api/series/<id>/exemple`).
            f = EXEMPLES_DIR / safe_filename(d.get("fichier") or "") if d.get("fichier") else None
            if f is not None and not f.is_file():
                return self.send_err("Vidéo exemple introuvable — redépose-la", 400)
            texte, url = str(d.get("brief") or ""), str(d.get("brief_url") or "").strip()
            consignes = str(d.get("consignes") or "").strip()[:CONSIGNES_MAX]
            ct = CONTRATS_DIR / safe_filename(d.get("contrat") or "") if d.get("contrat") else None
            if ct is not None and not ct.is_file():
                return self.send_err("Contrat introuvable — redépose-le", 400)
            if not f and not ct and not texte.strip() and not url:
                return self.send_err("Colle le brief ou dépose la vidéo exemple", 400)

            def travail(progres):
                t = texte
                if not t.strip() and url:
                    progres("Lecture du brief…")
                    t = brief_en_texte(brief.construire(url=url))
                if ct:
                    progres("Lecture du contrat…")
                    t = (t or "(aucun brief)") + "\n\nCONTRAT:\n" + brief.lire_contrat(ct)[:60000]
                t = (t or "(aucun brief)") + consignes_texte({"consignes": consignes})
                return ia.proposer_campagne(t, str(f) if f else None, progres)
            return self.send_json({"job": ia_lancer(travail)}, 202)

        if p == "/api/ia/decrire":
            # « Decris le montage » : une serie a partir d'une description.
            d = self.body_json()
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            desc = str(d.get("description") or "").strip()[:6000]
            if not desc:
                return self.send_err("Décris le montage que tu veux", 400)
            nom, camp_id = str(d.get("nom") or "").strip(), d.get("campaign_id")
            camp = plateau.campaign(int(camp_id)) if str(camp_id or "").isdigit() else None
            texte_brief = ""
            if camp and camp.get("brief_json"):
                try:
                    texte_brief = brief_en_texte(json.loads(camp["brief_json"]))
                except ValueError:
                    pass

            def travail(progres):
                prop = ia.decrire_serie(desc, texte_brief, progres)
                progres("Création de la série…")
                return ia_decrire_creer(prop, nom, camp_id)
            return self.send_json({"job": ia_lancer(travail)}, 202)

        if p == "/api/ia/creer":
            d = self.body_json()
            try:
                r = ia_creer(d.get("proposition") or {}, d.get("fichier") or "",
                             str(d.get("brief") or ""), str(d.get("brief_url") or ""),
                             str(d.get("exemple_url") or ""),
                             safe_filename(d.get("contrat") or ""))
            except (plateau.PlateauError, OSError, ValueError) as e:
                return self.send_err(str(e), 400)
            if str(d.get("consignes") or "").strip() and isinstance(r, dict) and r.get("serie_id"):
                consignes_poser(r["serie_id"], d.get("consignes"))
            return self.send_json(r, 201)

        # LE MONTEUR AGENT (27/11, monteur.py) : la conversation d'une serie.
        # Claude Code regle, essaie, regarde, corrige, et ecrit le code qui
        # manque. Un travail en fond : plusieurs minutes quand il verifie.
        if p == "/api/ia/agent":
            d = self.body_json()
            demande = str(d.get("question") or "").strip()[:6000]
            sid = str(d.get("serie_id") or "")
            c = load_serie(sid) if SAFE_ID.match(sid) else None
            images = precision_images(sid, d.get("images")) if c else []
            # Une image seule est une demande (« refais ça ») : sans texte,
            # on lui demande de la regarder et de dire ce qu'il en fait.
            if not demande and images:
                demande = "Regarde l'image jointe et fais ce qu'elle montre pour cette série."
            if not demande or not c:
                return self.send_err("Dis-moi quoi faire, dans une série", 400)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            hist = [(str(x.get("qui") or ""), str(x.get("texte") or "")[:2000])
                    for x in (d.get("historique") or [])[-16:] if isinstance(x, dict)]
            dicte = bool(d.get("dicte"))
            return self.send_json({"job": ia_lancer(lambda progres: monteur.travailler(
                sid, c.get("name") or sid, demande, hist, progres, dicte, images=images))})

        if p == "/api/ia/parler":
            d = self.body_json()
            demande = str(d.get("question") or "").strip()[:6000]
            if not demande:
                return self.send_err("Dis-moi quoi faire", 400)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            # Dicte au micro : whisper ecorche surtout les mots anglais du
            # metier (« hook » -> « c », « step » -> « st »). Claude a l'etat
            # sous les yeux, il retrouve de quoi on parle — s'il le sait.
            if d.get("telephone"):
                # Le telephone n'ajoute rien au plateau (pas de Claude Code
                # qui ecrit du code depuis le wifi) : ce qui manque se fera
                # depuis l'ordinateur.
                demande += ("\n\n(Demande faite depuis le TÉLÉPHONE : rien ne s'ajoute au plateau "
                            "d'ici. Pour ce qui va dans `manque`, dis que ça se fera en le redemandant "
                            "depuis l'ordinateur.)")
            if d.get("dicte"):
                demande += ("\n\n(Cette demande a été DICTÉE à voix haute et transcrite "
                            "automatiquement : des mots peuvent être mal écrits, surtout les "
                            "mots anglais — hook, step, clip, split, les noms de fichiers. "
                            "Retrouve ce qu'il a voulu dire d'après l'état de la série.)")
            # UNE VRAIE CONVERSATION (25/11, « assure-toi que c'est vraiment un
            # chat connecte a notre Claude, qu'il comprenne comme le Claude de
            # l'app ») : les 16 derniers messages, pas 10.
            hist = [(str(x.get("qui") or ""), str(x.get("texte") or "")[:2000])
                    for x in (d.get("historique") or [])[-16:] if isinstance(x, dict)]
            cid, sid = d.get("campaign_id"), d.get("serie_id")
            c = load_serie(sid) if sid else None
            if c and c.get("prise"):
                # Une serie « on the spot » : ce que le plateau fait DEJA seul
                # a chaque prise. Sans ca, « coupe les silences et les phrases
                # flop » se lisait comme une chose a construire.
                demande += ("\n\n(Rappel : cette série est en MONTAGE ON THE SPOT. Chaque prise du jour "
                            "devient UNE vidéo. À chaque prise, le plateau retire DÉJÀ tout seul les phrases "
                            "recommencées, les faux départs et ce que disent les règles de prise ; les silences "
                            "se règlent avec `silences` sur la première catégorie. Règles de prise actuelles : "
                            + (("« " + str(c.get("prise_notes")).strip() + " »") if str(c.get("prise_notes") or "").strip()
                               else "aucune")
                            + ". Ce qui concerne ce qu'il faut retirer ou garder de ce qui est DIT va dans "
                            "regles_prise (action serie). Ce que le monteur de l'exemple a posé sur l'image "
                            "(« ÉLÉMENTS REPRIS DE L'EXEMPLE » : captures, vidéos de l'app, autocollants, "
                            "logo, code) est DÉJÀ reposé tout seul au même moment sur chaque prise ; pour "
                            "changer un code ou enlever un élément, c'est l'action repris. Un autre texte "
                            "à l'écran copié de l'exemple serait faux demain : seulement si la personne "
                            "le donne mot pour mot.)")
            # `regarder` : la case « Decris le montage » de la serie. Claude
            # voit alors la vraie matiere et DEDUIT ce qui est vague.
            regarder = bool(d.get("regarder")) and c is not None
            try:
                if regarder:
                    imgs, dit = ia_regard(c)
                    r = ia.parler(demande, ia_contexte_detail(cid, sid) + dit, hist, imgs,
                                  autonome=True)
                else:
                    r = ia.parler(demande, ia_contexte_detail(cid, sid), hist,
                                  ia_images_video(c, demande))
            except ia.IAError as e:
                return self.send_err(str(e), 502)
            ch = ia_traduire(r.get("actions"), cid, sid)
            # LA RELECTURE (voir ia.relire) : toujours pour la case d'une
            # serie — c'est la qu'on decrit son montage en vrac — et, pour
            # le Monteur de la barre, des qu'une action a ete refusee. Une
            # relecture en panne ne casse rien : on garde le premier jet.
            if regarder or any(x.get("erreur") for x in ch):
                try:
                    ctx = ia_contexte_detail(cid, sid)
                    r2 = ia.relire(demande, ctx, r,
                                   [x["texte"] for x in ch if not x.get("erreur")],
                                   [x["texte"] for x in ch if x.get("erreur")], regarder)
                except Exception:                               # noqa: BLE001
                    r2 = None
                if r2:
                    r2.setdefault("manque", r.get("manque"))
                    r, ch = r2, ia_traduire(r2.get("actions"), cid, sid)
            # La reponse s'affiche telle quelle (texte, sauts de ligne gardes) :
            # les « ** » d'un titre en Markdown s'y verraient comme des etoiles.
            rep = re.sub(r"\*\*|__|^#+\s*", "", str(r.get("reponse") or ""), flags=re.M)
            return self.send_json({"reponse": rep, "changements": ch,
                                   # 1500 : c'est la demande que Claude Code recoit
                                   # pour l'ajouter au plateau (consLancer).
                                   "manque": str(r.get("manque") or "").strip()[:1500],
                                   "raisonnement": [
                                       f"{x.get('demande')} → {x.get('comment')}"[:400]
                                       for x in (r.get("raisonnement") or [])
                                       if isinstance(x, dict)][:20]})

        # LA DICTEE : le son du micro -> le texte, par whisper, sur la
        # machine (voir transcription.dicter). Le fichier ne reste pas.
        if p == "/api/ia/dicter":
            if not transcription.disponible():
                return self.send_err("Il faut le modèle de sous-titres pour dicter "
                                     "(panneau de l'app, à côté du nom)", 503)
            if int(self.headers.get("Content-Length") or 0) > 40 * 1024 * 1024:
                return self.send_err("Enregistrement trop long", 413)
            ext = (parse_qs(u.query).get("ext") or ["webm"])[0]
            ext = ext if ext in ("webm", "m4a", "ogg", "wav", "mp4") else "webm"
            tmp = Path(tempfile.mkdtemp(prefix="plateau-dictee-"))
            try:
                err = self.recevoir(tmp / f"voix.{ext}")
                if err:
                    return self.send_err(err, 400)
                t = transcription.dicter(tmp / f"voix.{ext}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            if t is None:
                return self.send_err("Je n'ai pas réussi à lire l'enregistrement", 500)
            return self.send_json({"texte": t[:4000]})

        if p == "/api/ia/photo":
            d = self.body_json()
            return self.send_json({"photo": ia_photo(
                [str(x) for x in (d.get("series") or [])][:20],
                [str(x) for x in (d.get("campagnes") or [])][:20])})

        if p == "/api/ia/annuler":
            if not ia_annuler(str(self.body_json().get("photo") or "")):
                return self.send_err("Plus rien à annuler", 404)
            return self.send_json({"ok": True})

        if p == "/api/ia/question":
            d = self.body_json()
            question = str(d.get("question") or "").strip()[:2000]
            if not question:
                return self.send_err("Pose une question", 400)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            hist = [(str(x.get("qui") or ""), str(x.get("texte") or "")[:1500])
                    for x in (d.get("historique") or [])[-8:] if isinstance(x, dict)]
            try:
                r = ia.repondre(question, ia_contexte(d.get("campaign_id"), d.get("serie_id")), hist)
            except ia.IAError as e:
                return self.send_err(str(e), 502)
            return self.send_json({"reponse": r})

        m = re.match(r"^/api/series/([^/]+)/vrac$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            nom = safe_filename((parse_qs(u.query).get("name") or [""])[0])
            journal_depot(cid, "vrac", nom, self.headers.get("Content-Length"))
            if Path(nom).suffix.lower() not in remixer.VIDEO_EXTS:
                return self.send_err(f"Format vidéo non supporté : {Path(nom).suffix or '?'}", 415)
            vd = vrac_dir(cid)
            vd.mkdir(parents=True, exist_ok=True)
            dest, i = vd / nom, 1
            while dest.exists():
                dest = vd / f"{Path(nom).stem}-{i}{Path(nom).suffix}"
                i += 1
            err = self.recevoir(dest)
            if err:
                return self.send_err(err, 500)
            if ia.duree(dest) <= 0:
                dest.unlink(missing_ok=True)
                return self.send_err(f"« {nom} » n'est pas une vidéo lisible", 415)
            return self.send_json({"ok": True, "name": dest.name})

        # Un clip reste du vrac: le ranger a la main, ou le retirer. Le
        # retirer efface la COPIE envoyee au plateau — l'original est
        # toujours sur le telephone ou le disque d'ou il vient.
        # GLISSER UN CLIP DANS UNE AUTRE CATEGORIE (23/11, « si des clips
        # sont mal tries, faut pouvoir les drag and drop »). Le fichier
        # change de dossier, ses reglages par nom (decoupe, calage) le
        # suivent. Meme garde que partout : on ne SORT jamais un fichier
        # d'un dossier lie hors de clips/.
        m = re.match(r"^/api/series/([^/]+)/clip/deplacer$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            nom = safe_filename(d.get("clip") or "")
            src = next((x for x in c["slots"] if x["id"] == d.get("de")), None)
            dest = next((x for x in c["slots"] if x["id"] == d.get("vers")), None)
            if not src or not dest or dest.get("split_role") == "etape":
                return self.send_err("Catégorie introuvable", 404)
            if src["id"] == dest["id"]:
                return self.send_json(serie_detail(cid))
            f = next((Path(x) for x in remixer.slot_clips_all(SERIES_DIR / cid, src)
                      if os.path.basename(str(x)) == nom), None)
            if not d.get("clip") or not f or not f.is_file():
                return self.send_err("Clip introuvable", 404)
            if not (within(SERIES_DIR / cid, f) or within(CLIPS_DIR, f)):
                return self.send_err("Ce clip vit dans un dossier lié hors du plateau : "
                                     "déplace-le depuis le Finder.", 409)
            try:
                neuf = ranger_clip(cid, dest, f)
            except OSError as e:
                return self.send_err(f"Déplacement impossible : {e}", 500)
            for cle in ("par_clip", "sync"):
                v = (src.get(cle) or {}).pop(nom, None)
                if v is not None:
                    dest.setdefault(cle, {})[neuf.name] = v
                if cle in src and not src[cle]:
                    src.pop(cle)
            if isinstance(src.get("hidden"), list) and nom in src["hidden"]:
                src["hidden"].remove(nom)
            save_serie(c)
            return self.send_json(serie_detail(cid))

        # L'OUTIL DE COUPE : la copie de travail d'un clip (voir
        # `clip_apercu`), puis la decoupe choisie (`clip_coupe`).
        m = re.match(r"^/api/series/([^/]+)/clip/(apercu|coupe)$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            nom = safe_filename(str(d.get("clip") or ""))
            sid = str(d.get("slot") or "")
            if not d.get("clip") or not SAFE_ID.match(sid):
                return self.send_err("Clip introuvable", 404)
            if m.group(2) == "apercu":
                r = clip_apercu(cid, sid, nom)
                return self.send_json(r) if r else self.send_err("Aperçu impossible pour ce clip", 404)
            try:
                return self.send_json(clip_coupe(
                    cid, sid, nom, d.get("debut"), d.get("fin"),
                    d["repere"] if "repere" in d else ...))
            except ValueError as e:
                return self.send_err(str(e), 400)

        m = re.match(r"^/api/series/([^/]+)/vrac/(ranger|retirer)$", p)
        if m:
            cid = m.group(1)
            d = self.body_json()
            f = vrac_dir(cid) / safe_filename(d.get("clip") or "")
            if not d.get("clip") or not f.is_file() or not within(vrac_dir(cid), f):
                return self.send_err("Clip introuvable", 404)
            if m.group(2) == "retirer":
                f.unlink()
                return self.send_json({"ok": True})
            c = load_serie(cid)
            slot = next((x for x in (c or {}).get("slots", []) if x["id"] == d.get("slot")), None)
            if not slot or slot.get("split_role") == "etape":
                return self.send_err("Catégorie introuvable", 404)
            return self.send_json({"ok": True, "name": ranger_clip(cid, slot, f).name})

        # La video exemple arrive APRES la campagne: Claude la lit avec le
        # brief de la campagne et propose les categories, qu'on relit avant
        # `ia_refaire`. Meme analyse que la creation, rien de plus.
        # MONTAGE ON THE SPOT : la video exemple et les precisions reglent
        # l'habillage de la serie, sans proposition a relire.
        # LE SCRIPT DE L'EXEMPLE (voir `script_exemple`). {texte} enregistre
        # le script corrige a la main ; sinon on (re)transcrit et on
        # (re)ecrit, avec une `consigne` facultative.
        m = re.match(r"^/api/series/([^/]+)/script$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            if "texte" in d:
                f = dict(c.get("script_exemple") or {})
                f["adapte"] = str(d.get("texte") or "")[:8000]
                f["main"] = 1
                c["script_exemple"] = f
                save_serie(c)
                return self.send_json({"script_exemple": f})
            consigne = str(d.get("consigne") or "")[:600]
            return self.send_json({"job": ia_lancer(
                lambda progres: script_exemple(cid, progres, consigne))}, 202)

        m = re.match(r"^/api/series/([^/]+)/prise/retirer$", p)
        if m:
            try:
                n, ou = prise_retirer(m.group(1), str(self.body_json().get("clip") or ""))
            except PermissionError as e:
                return self.send_err(str(e), 409)
            except FileNotFoundError as e:
                return self.send_err(str(e), 404)
            except (OSError, ValueError) as e:
                return self.send_err(str(e), 400)
            return self.send_json({"ok": True, "fichiers": n, "ou": ou})

        m = re.match(r"^/api/series/([^/]+)/exemple/retirer$", p)
        if m:
            try:
                ou = exemple_retirer(m.group(1))
            except (OSError, ValueError) as e:
                return self.send_err(str(e), 400)
            return self.send_json({"ok": True, "ou": ou})

        # Fonctionnalité ajoutée : REMPLACER un element repris de l'exemple
        # par une image ou une video a nous (?id=<element>&name=<fichier>,
        # le corps EST le fichier). Il est pose au meme moment et dans la
        # meme boite que l'element (`remixer.calque_pour`). Range a cote de
        # l'exemple, donc retire avec lui ; une relecture du calque le perd
        # (les elements sont refaits et renumerotes).
        m = re.match(r"^/api/series/([^/]+)/calque/remplacer$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            qs = parse_qs(u.query)
            e = next((x for x in (c.get("calque") or {}).get("elements") or []
                      if str(x.get("id")) == (qs.get("id") or [""])[0]), None)
            if not e or not str(e.get("id") or "").isdigit():
                return self.send_err("Élément introuvable", 404)
            ext = Path(safe_filename((qs.get("name") or [""])[0])).suffix.lower()
            if ext not in remixer.VIDEO_EXTS and ext not in remixer.IMAGE_EXTS:
                return self.send_err("Dépose une image ou une vidéo", 415)
            ed = exemple_dir(cid)
            ed.mkdir(parents=True, exist_ok=True)
            n = int(e["id"])
            dest = ed / f"calque-{n}-remplace{ext}"
            err = self.recevoir(dest)
            if err:
                return self.send_err(err, 500)
            vg = ed / f"calque-{n}-nous.png"
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(dest), "-frames:v", "1",
                                "-vf", "scale=240:-2", str(vg)], capture_output=True)
            if r.returncode != 0 or not vg.is_file():
                dest.unlink(missing_ok=True)
                return self.send_err("Ce fichier ne se lit pas comme une image ni une vidéo", 415)
            vieux = str(e.get("remplace") or "")
            if vieux and vieux != dest.name:
                (ed / safe_filename(vieux)).unlink(missing_ok=True)
            e["remplace"] = dest.name
            e.pop("off", None)                  # remplacer, c'est vouloir le voir
            save_serie(c)
            return self.send_json({"ok": True})

        # LE CALQUE DE L'EXEMPLE : {refaire} le relit (un travail de fond),
        # {id, off} met un element de cote ou le remet, {id, texte} donne
        # NOTRE valeur a un texte a remplacer (un code).
        m = re.match(r"^/api/series/([^/]+)/calque$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            if d.get("refaire"):
                ok, raison = ia.disponible()
                if not ok:
                    return self.send_err(raison, 503)
                return self.send_json({"job": ia_lancer(
                    lambda progres: {"reponse": calque_phrase(calque_analyser(cid, progres))})}, 202)
            cq = c.get("calque") or {}
            e = next((x for x in cq.get("elements") or [] if str(x.get("id")) == str(d.get("id"))), None)
            if not e:
                return self.send_err("Élément introuvable", 404)
            if "off" in d:
                if d.get("off"): e["off"] = 1
                else: e.pop("off", None)
            # Fonctionnalité ajoutée : {id, original: true} retire NOTRE
            # fichier et remet l'element de l'exemple.
            if d.get("original") and e.get("remplace"):
                ed = exemple_dir(cid)
                (ed / safe_filename(str(e.pop("remplace")))).unlink(missing_ok=True)
                (ed / f"calque-{safe_filename(str(e.get('id')))}-nous.png").unlink(missing_ok=True)
            if "texte" in d and str(d.get("texte") or "").strip():
                e["texte_nous"] = str(d.get("texte") or "").strip()[:200]
                cq["inconnus"] = [x["nom"] for x in cq.get("elements") or [] if x.get("texte_nous") == "?"]
            # Fonctionnalité ajoutée : {id, declencheur, place} lie l'element
            # a ce qui est dit (« ember » ; « rip pack, open pack ») au lieu
            # de son moment fixe ; place « tete » = au-dessus de la tete
            # jusqu'a la fin de la phrase, sinon a sa place de l'exemple.
            # Un declencheur vide le remet a son moment de l'exemple.
            if "declencheur" in d:
                dcl = str(d.get("declencheur") or "").strip()[:200]
                if dcl:
                    e["declencheur"] = dcl
                    e["decl_place"] = "tete" if d.get("place") == "tete" else "exemple"
                    e.pop("off", None)
                else:
                    e.pop("declencheur", None)
                    e.pop("decl_place", None)
            # Fonctionnalité ajoutée : {id, echanger: <autre id>} échange la
            # PLACE de deux éléments (« mets Premiere sous Better et CapCut
            # sous Best ») : chacun garde son image et son moment, il prend
            # la boîte de l'autre. Le nom suit (« (haut, Better) »). Une
            # relecture de l'exemple le perd, comme les autres retouches.
            if d.get("echanger") is not None:
                o = next((x for x in cq.get("elements") or []
                          if str(x.get("id")) == str(d.get("echanger"))), None)
                if not o or o is e:
                    return self.send_err("Élément à échanger introuvable", 404)
                for k in ("px", "x", "y", "l", "h"):
                    if k in e or k in o:
                        e[k], o[k] = o.get(k), e.get(k)
                pe = re.search(r"\(([^)]*)\)\s*$", str(e.get("nom") or ""))
                po = re.search(r"\(([^)]*)\)\s*$", str(o.get("nom") or ""))
                if pe and po:
                    e["nom"] = e["nom"][:pe.start()] + f"({po.group(1)})"
                    o["nom"] = o["nom"][:po.start()] + f"({pe.group(1)})"
            save_serie(c)
            return self.send_json({"ok": True})

        # LES FORMATS D'UNE SERIE ON THE SPOT (28/11) : reprendre un ancien
        # exemple d'un clic (sans le relire), ou l'oublier.
        m = re.match(r"^/api/series/([^/]+)/format$", p)
        if m:
            cid = m.group(1)
            if not load_serie(cid):
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            try:
                if d.get("reprendre"):
                    format_reprendre(cid, str(d["reprendre"]))
                elif d.get("oublier"):
                    format_oublier(cid, str(d["oublier"]))
                else:
                    return self.send_err("Rien à faire", 400)
            except FileNotFoundError as e:
                return self.send_err(str(e), 404)
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json(serie_detail(cid))

        # LES IMAGES AUTO d'un clip : en mettre une de cote (ou la remettre),
        # ou tout rechercher a la prochaine generation (`refaire`).
        m = re.match(r"^/api/series/([^/]+)/images-auto$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            nom = safe_filename(d.get("clip") or "")
            src = next((x for sl in c.get("slots") or [] for x in remixer.slot_clips_all(SERIES_DIR / cid, sl)
                        if Path(str(x)).name == nom), None)
            if not src:
                return self.send_err("Clip introuvable", 404)
            try:
                if d.get("refaire"):
                    images_auto.oublier(SERIES_DIR / cid, src)
                    return self.send_json({"ok": True})
                f = images_auto.mettre_de_cote(SERIES_DIR / cid, src, str(d.get("sujet") or ""),
                                               d.get("off", True) is not False)
            except FileNotFoundError as e:
                return self.send_err(str(e), 404)
            return self.send_json({"images": f.get("images") or []})

        # Corriger a la main les passages rates d'une prise (secondes de la
        # prise) — le meme geste que l'outil `rates` du controle de Claude.
        m = re.match(r"^/api/series/([^/]+)/prise/rates$", p)
        if m:
            d = self.body_json()
            try:
                jete = prise_rates(m.group(1), d.get("clip") or "",
                                   [(x.get("debut"), x.get("fin"), x.get("texte") or "")
                                    for x in d.get("retirer") or [] if isinstance(x, dict)],
                                   [(x.get("debut"), x.get("fin"))
                                    for x in d.get("garder") or [] if isinstance(x, dict)])
            except FileNotFoundError as e:
                return self.send_err(str(e), 404)
            except ValueError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"jete": jete})

        m = re.match(r"^/api/series/([^/]+)/gabarit$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            if "consignes" in d:
                consignes_poser(cid, d.get("consignes"))
                c = load_serie(cid)
            if "notes" in d:
                t = str(d.get("notes") or "").strip()[:2000]
                if t: c["prise_notes"] = t
                else: c.pop("prise_notes", None)
                save_serie(c)
                c = load_serie(cid)
            if d.get("fichier"):
                f = EXEMPLES_DIR / safe_filename(d.get("fichier") or "")
                if not f.is_file():
                    return self.send_err("Dépose d'abord la vidéo exemple", 400)
                if FORMAT_EN_COURS.get(cid):
                    return self.send_err("Un autre exemple est en train d'être lu — attends qu'il ait fini", 409)
                # UN NOUVEL EXEMPLE = UN NOUVEAU FORMAT (voir `format_neuf`) :
                # l'ancien part aux archives, l'habillage repart de zero.
                format_neuf(cid, f.name, d.get("exemple_url") or "")
            nouvel_exemple = bool(d.get("fichier"))
            ok, raison = ia.disponible()
            if not ok:
                # Sans Claude, l'exemple et les precisions sont gardes :
                # rien n'est perdu, rien n'est regle. Le script de l'exemple,
                # lui, se transcrit quand meme (whisper suffit).
                if nouvel_exemple:
                    def transcrire_seul():
                        # Sans modele de sous-titres, il n'y a rien a transcrire :
                        # ce n'est pas une panne, pas de « Traceback » au journal.
                        try:
                            script_exemple(cid)
                        except (ValueError, OSError):
                            pass
                    threading.Thread(target=transcrire_seul, daemon=True).start()
                return self.send_json({"job": "", "raison": raison})

            if nouvel_exemple:
                FORMAT_EN_COURS[cid] = True

            def travail(progres):
                try:
                    # Un NOUVEL exemple : d'abord ce qui est pose dessus (le
                    # calque), pour que le reglage sache que c'est deja repris.
                    cq = None
                    if nouvel_exemple:
                        try:
                            cq = calque_analyser(cid, progres)
                        except Exception as e:              # noqa: BLE001
                            print(f"[calque] {cid} : {e}", flush=True)
                    r = gabarit_regler(cid, progres, rythme=nouvel_exemple)
                    # Les changements sont APPLIQUES ICI, plus par la page :
                    # une page fermee pendant la lecture ne laissait plus le
                    # format a moitie fait (calque pose, sous-titres jamais
                    # regles), et une prise deposee juste apres attend ce
                    # moment-la (`format_attendre`).
                    photo, faits, restent = ia_appliquer_ici(cid, r.get("changements") or [])
                    r.update(applique=True, photo=photo, faits=faits, changements=restent)
                    if cq:
                        r["reponse"] = (calque_phrase(cq) + "\n\n" + (r.get("reponse") or "")).strip()
                    # ... et son script. Une panne ici ne fait pas echouer le
                    # reglage, deja fait.
                    if nouvel_exemple:
                        try:
                            script_exemple(cid, progres)
                        except Exception:                   # noqa: BLE001
                            pass
                        try:
                            format_sauver(cid)              # l'archive suit le format pret
                        except Exception:                   # noqa: BLE001
                            pass
                    return r
                finally:
                    if nouvel_exemple:
                        FORMAT_EN_COURS.pop(cid, None)
            return self.send_json({"job": ia_lancer(travail)}, 202)

        m = re.match(r"^/api/series/([^/]+)/exemple(/appliquer)?$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            if "consignes" in d and not m.group(2):
                consignes_poser(cid, d.get("consignes"))
                c = load_serie(cid)
            if d.get("refaire") and not m.group(2):
                # « Réanalyser »: la video deja attachee repart dans
                # exemples/ comme un nouveau depot — `ia_attacher_exemple`
                # vide le dossier de la serie avant de recopier.
                vieux = next(iter(sorted(exemple_dir(cid).glob("exemple.*"))), None) \
                    if exemple_dir(cid).is_dir() else None
                if not vieux:
                    return self.send_err("Cette série n'a pas de vidéo exemple", 400)
                EXEMPLES_DIR.mkdir(exist_ok=True)
                nom = f"{uuid.uuid4().hex[:8]}-reanalyse{vieux.suffix.lower()}"
                shutil.copy2(str(vieux), str(EXEMPLES_DIR / nom))
                d["fichier"] = nom
            f = EXEMPLES_DIR / safe_filename(d.get("fichier") or "")
            if not d.get("fichier") or not f.is_file():
                return self.send_err("Dépose d'abord la vidéo exemple", 400)
            if m.group(2):
                try:
                    return self.send_json(ia_refaire(
                        cid, d.get("proposition") or {}, d["fichier"],
                        d.get("exemple_url") if "exemple_url" in d else None))
                except (OSError, ValueError) as e:
                    return self.send_err(str(e), 400)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            t = exemple_brief(c)
            # Les clips deja filmes partent avec l'exemple : le montage se
            # decide en les regardant (voir `ia_fiches_clips`).
            return self.send_json({"job": ia_lancer(
                lambda progres: ia.proposer_campagne(
                    t, str(f), progres, clips=ia_fiches_clips(cid, progres))),
                "fichier": f.name}, 202)

        # Le script mot pour mot des categories d'une serie deja creee
        # (20/11) : les series d'avant n'en avaient pas, et en refaire une
        # pour l'obtenir ferait perdre clips et reglages.
        m = re.match(r"^/api/series/([^/]+)/scripts$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            return self.send_json({"job": ia_lancer(lambda pr: ia_scripts(cid, pr))}, 202)

        # LES BONS MOMENTS : la partie utile des clips (voir `ia_moments`).
        # Reponse directe, pas un travail en fond : c'est une des requetes
        # que le Monteur enchaine, et la suivante doit voir le resultat.
        m = re.match(r"^/api/series/([^/]+)/moments$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            direct = (d.get("entier") or d.get("coupe_debut") is not None
                      or d.get("coupe_fin") is not None)
            if not direct:
                ok, raison = ia.disponible()
                if not ok:
                    return self.send_err(raison, 503)
            try:
                faits = ia_moments(
                    cid, slot_id=str(d.get("slot") or "") or None,
                    clip=safe_filename(str(d["clip"])) if d.get("clip") else None,
                    consigne=str(d.get("consigne") or "")[:600],
                    neufs=bool(d.get("neufs")), entier=bool(d.get("entier")),
                    coupe_debut=d.get("coupe_debut"), coupe_fin=d.get("coupe_fin"))
            except ia.IAError as e:
                return self.send_err(str(e), 502)
            except ValueError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"faits": [dict(x, dit=moments_dit(x)) for x in faits]})

        # LE CALAGE d'un split (voir `ia_calage`). Reponse directe, comme
        # `/moments` : c'est une requete que le Monteur enchaine.
        m = re.match(r"^/api/series/([^/]+)/calage$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            try:
                faits = ia_calage(
                    cid, None,
                    str(d["moment_bas"])[:300] if d.get("moment_bas") is not None else None,
                    str(d["moment_haut"])[:300] if d.get("moment_haut") is not None else None,
                    bool(d.get("etapes")) if d.get("etapes") is not None else None,
                    neufs=bool(d.get("neufs")))
            except ia.IAError as e:
                return self.send_err(str(e), 502)
            return self.send_json({"faits": faits})

        m = re.match(r"^/api/series/([^/]+)/trier$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            return self.send_json({"job": ia_lancer(lambda pr: ia_clips_arrives(cid, pr))}, 202)

        if p == "/api/videos":
            try:
                vid = plateau.create_video(self.body_json())
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"id": vid}, 201)

        if p == "/api/tasks":
            d = self.body_json()
            try:
                tid = plateau.create_task(d.get("text"), d.get("recurrent"))
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"id": tid}, 201)

        if p == "/api/ideas":
            d = self.body_json()
            try:
                iid = plateau.create_idea(d.get("text"), d.get("section"))
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"id": iid}, 201)

        # Deposer le reel de reference. Corps brut, comme l'envoi d'un
        # clip dans une serie (`/api/series/<id>/upload`).
        if p == "/api/templates/deposer":
            # `_post` ne garde que le chemin: la query se relit ici.
            qs = parse_qs(u.query)
            nom = safe_filename((qs.get("name") or [""])[0])
            nom = nom or f"reel-{uuid.uuid4().hex[:6]}.mp4"
            tpl.SOURCES.mkdir(parents=True, exist_ok=True)
            dest = tpl.SOURCES / nom
            tige, i = Path(nom).stem, 1
            while dest.exists():
                dest = tpl.SOURCES / f"{tige}-{i}{Path(nom).suffix}"
                i += 1
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.send_err("Fichier vide", 400)
            part = dest.with_suffix(dest.suffix + ".part")
            try:
                with open(part, "wb") as f:
                    reste = n
                    while reste > 0:
                        self._corps_lu = True
                        bloc = self.rfile.read(min(1024 * 1024, reste))
                        if not bloc:
                            raise IOError("transfert interrompu")
                        f.write(bloc)
                        reste -= len(bloc)
                os.replace(str(part), str(dest))
            except Exception as e:                              # noqa: BLE001
                part.unlink(missing_ok=True)
                return self.send_err(f"Dépôt échoué : {e}", 500)
            if tpl.duree(dest) <= 0:
                dest.unlink(missing_ok=True)
                return self.send_err(f"« {nom} » n'est pas une vidéo lisible", 415)
            return self.send_json({"fichier": dest.name})

        # Analyser rend un BROUILLON: rien n'est range tant qu'on n'a pas
        # nomme le template. On corrige d'abord, on enregistre ensuite.
        if p == "/api/templates/analyser":
            d = self.body_json()
            f = tpl.SOURCES / safe_filename(d.get("fichier") or "")
            if not f.exists():
                return self.send_err("Fichier introuvable", 404)
            try:
                return self.send_json(tpl.analyser(str(f), fine=bool(d.get("fine"))))
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Analyse : {e}", 500)

        if p == "/api/templates":
            d = self.body_json()
            t = d.get("template") or {}
            if not t.get("plans"):
                return self.send_err("Template vide", 400)
            src = tpl.SOURCES / safe_filename(d.get("fichier") or "")
            tid = tpl.ranger(t, nom=(d.get("nom") or "").strip() or None,
                             source=str(src) if src.exists() else None,
                             garder_musique=bool(d.get("musique", True)))
            # Les plans coches « garder » sont decoupes maintenant: le
            # template devient autonome et survit a la disparition du reel.
            soucis = (tpl.majuscules_origine(tid, str(src) if src.exists() else None)
                      if any(p.get("garder") for p in (t.get("plans") or [])) else [])
            r = tpl.charger(tid)
            r["soucis"] = soucis
            return self.send_json(r)

        # Un clip pour un plan. Corps brut, comme le reel de reference.
        # Le navigateur ne donne JAMAIS le chemin d'un fichier choisi — il
        # ne donne que son contenu. On le recopie donc dans le template,
        # ce qui a un avantage: le montage reste rejouable meme si la
        # video d'origine quitte la photothèque.
        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/clip$", p)
        if m:
            tid = m.group(1)
            if not tpl.charger(tid):
                return self.send_err("Template introuvable", 404)
            qs = parse_qs(u.query)
            nom = safe_filename((qs.get("name") or [""])[0]) or f"{uuid.uuid4().hex[:8]}.mp4"
            d = tpl.chemin_template(tid) / "clips"
            d.mkdir(parents=True, exist_ok=True)
            dest = d / nom
            tige, i = Path(nom).stem, 1
            while dest.exists():
                dest = d / f"{tige}-{i}{Path(nom).suffix}"
                i += 1
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.send_err("Fichier vide", 400)
            part = dest.with_suffix(dest.suffix + ".part")
            try:
                with open(part, "wb") as f:
                    reste = n
                    while reste > 0:
                        self._corps_lu = True
                        bloc = self.rfile.read(min(1024 * 1024, reste))
                        if not bloc:
                            raise IOError("transfert interrompu")
                        f.write(bloc)
                        reste -= len(bloc)
                os.replace(str(part), str(dest))
            except Exception as e:                              # noqa: BLE001
                part.unlink(missing_ok=True)
                return self.send_err(f"Envoi échoué : {e}", 500)
            # UNE IMAGE TIENT LA PLACE D'UN PLAN. On la fige tout de
            # suite a la duree exacte de ce plan: l'aval ne voit alors
            # qu'un clip ordinaire, et surtout elle ne peut plus etre
            # « trop courte ».
            t = tpl.charger(tid)
            if tpl.est_image(dest):
                try:
                    i = int((qs.get("plan") or ["0"])[0])
                except (TypeError, ValueError):
                    i = 0
                plans_ = t.get("plans") or []
                if not (0 <= i < len(plans_)):
                    dest.unlink(missing_ok=True)
                    return self.send_err("Plan inconnu", 400)
                # Le nom de la video figee se derive du nom SANS son
                # extension: « photo.jpg » et « photo.heic » donnaient
                # tous deux « photo-fige.mp4 », et le second ecrasait le
                # clip du premier plan en silence.
                fige = dest.with_name(Path(dest).stem + "-fige.mp4")
                k = 1
                while fige.exists():
                    fige = dest.with_name(f"{Path(dest).stem}-fige-{k}.mp4")
                    k += 1
                # On GARDE l'original a cote de la version figee. Il etait
                # efface, et le jour ou la facon de poser l'image a change
                # (rognee -> entiere sur fond noir), les photos deja
                # envoyees n'ont pas pu etre refaites: il a fallu les
                # redeposer une a une. Une photo pese quelques megaoctets,
                # la garder coute moins cher que la redemander.
                souci = tpl.image_en_video(dest, fige, plans_[i]["duree"],
                                           t.get("w") or 1080,
                                           t.get("h") or 1920,
                                           t.get("fps") or 30)
                if souci:
                    dest.unlink(missing_ok=True)
                    return self.send_err(souci, 415)
                return self.send_json({"chemin": str(fige), "nom": dest.name,
                                       "duree": round(tpl.duree(fige), 3),
                                       "image": True})
            d_sec = tpl.duree(dest)
            if d_sec <= 0:
                dest.unlink(missing_ok=True)
                return self.send_err(
                    f"« {nom} » n'est ni une vidéo ni une image lisible", 415)
            return self.send_json({"chemin": str(dest), "nom": dest.name,
                                   "duree": round(d_sec, 3)})

        # Ouvrir le dossier des montages dans le Finder. Il est cree au
        # passage: un dossier qui n'a jamais servi n'existe pas encore, et
        # le Finder repondrait « introuvable » sur un template tout neuf.
        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/dossier$", p)
        if m:
            tid = m.group(1)
            if not tpl.charger(tid):
                return self.send_err("Template introuvable", 404)
            d = tpl.dossier_rendus(tid, creer=True)
            err = portable.reveler(d)
            if err:
                return self.send_err(err, 500)
            return self.send_json({"dossier": d})

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/apercu$", p)
        if m:
            d = self.body_json()
            try:
                i = int(d.get("plan") or 0)
            except (TypeError, ValueError):
                return self.send_err("Plan invalide", 400)
            try:
                r = tpl.apercu_texte(m.group(1), i,
                                     taille=d.get("taille"), larg=d.get("larg"),
                                     lead=d.get("lead"), texte=d.get("texte"))
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Aperçu : {e}", 500)
            if not r:
                return self.send_err("Rien à dessiner", 400)
            nom, hpx, w, h = r
            # `v` casse le cache du navigateur: le fichier garde le meme
            # nom d'un reglage a l'autre, sinon on reverrait l'ancien.
            return self.send_json({"png": f"/media/tplapercu/{m.group(1)}/{nom}"
                                          f"?v={int(time.time() * 1000)}",
                                   "h": hpx, "w": w, "video_h": h})

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/remesurer$", p)
        if m:
            try:
                faits, souci = tpl.remesurer(m.group(1))
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Mesure : {e}", 500)
            if souci:
                return self.send_err(souci, 400)
            return self.send_json({"ok": True, "plans": faits,
                                   "template": tpl.charger(m.group(1))})

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/monter$", p)
        if m:
            tid = m.group(1)
            t = tpl.charger(tid)
            if not t:
                return self.send_err("Template introuvable", 404)
            clips = [str(x) for x in (self.body_json().get("clips") or [])]
            soucis = tpl.controler(t, clips)
            manquant = [x for x in soucis if x["souci"] == "aucun clip"]
            if manquant:
                return self.send_err(
                    f"Il manque un clip pour le plan {manquant[0]['plan']}", 400)
            try:
                fichier = tpl.monter(tid, clips)
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Montage : {e}", 500)
            return self.send_json({"fichier": os.path.basename(fichier),
                                   "avertissements": soucis})

        # Une campagne a monter: un nom suffit, le reste se remplit dans
        # la fiche et dans l'arbre des comptes.
        if p == "/api/onboarding":
            d = self.body_json()
            nom = (d.get("name") or "").strip()
            if not nom:
                return self.send_err("Donne un nom à la campagne", 400)
            try:
                cid = plateau.create_campaign({"name": nom, "stage": "onbo",
                                               "convo_url": (d.get("convo_url") or "").strip(),
                                               "convo_ou": (d.get("convo_ou") or "").strip()})
            except plateau.PlateauError as e:
                return self.send_err(str(e), 400)
            return self.send_json(plateau.campaign(cid))

        # « Envoyer vers la vue d'ensemble »: on vide l'etape, rien n'est
        # recopie. Le brief, les identifiants et les pseudos etaient deja
        # sur cette campagne — c'est tout l'interet de l'etape.
        # UNE QUESTION SUR LA CAMPAGNE : brief, contrat et fiche lus ensemble.
        m = re.match(r"^/api/campaigns/(\d+)/question$", p)
        if m:
            d = self.body_json()
            q_ = str(d.get("question") or "").strip()[:2000]
            if not q_:
                return self.send_err("Pose ta question", 400)
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            hist = [(str(x.get("qui") or ""), str(x.get("texte") or "")[:1200])
                    for x in (d.get("historique") or [])[-6:] if isinstance(x, dict)]
            try:
                return self.send_json(camp_question(m.group(1), q_, hist))
            except ValueError as e:
                return self.send_err(str(e), 404)
            except ia.IAError as e:
                return self.send_err(str(e), 502)

        m = re.match(r"^/api/campaigns/(\d+)/lancer$", p)
        if m:
            cid = int(m.group(1))
            c = plateau.campaign(cid)
            if not c:
                return self.send_err("Campagne introuvable", 404)
            plateau.update_campaign(cid, {"stage": ""})
            return self.send_json(plateau.campaign(cid))

        m = re.match(r"^/api/campaigns/(\d+)/posted$", p)
        if m:
            cid = int(m.group(1))
            if not plateau.campaign(cid):
                return self.send_err("Campagne introuvable", 404)
            delta = self.body_json().get("delta")
            try:
                delta = int(delta)
            except (TypeError, ValueError):
                return self.send_err("delta doit être +1 ou -1", 400)
            n = plateau.bump_posted(cid, 1 if delta > 0 else -1)
            return self.send_json({"posted_today": n})

        # Lire (ou relire) le brief. Deux entrees, une seule sortie:
        # un lien Notion, ou du texte colle quand il n'y a pas de jeton
        # — ou quand le brief n'est pas dans Notion du tout.
        m = re.match(r"^/api/campaigns/(\d+)/brief$", p)
        if m:
            cid = int(m.group(1))
            c = plateau.campaign(cid)
            if not c:
                return self.send_err("Campagne introuvable", 404)
            d = self.body_json()
            url = (d.get("url") or "").strip()
            texte = d.get("texte") or ""
            # « Relire » sans rien passer: on reprend le lien deja range.
            if not url and not texte.strip():
                url = c.get("brief_url") or ""
            try:
                b = brief.construire(url=url, texte=texte)
            except brief.BriefError as e:
                return self.send_err(str(e), 400)
            except Exception as e:                          # noqa: BLE001
                return self.send_err(f"Brief : {e}", 500)
            plateau.update_campaign(cid, {
                "brief_url": b.get("url") or (c.get("brief_url") or ""),
                "brief_json": json.dumps(b, ensure_ascii=False),
                "brief_at": str(b.get("at") or "")})
            return self.send_json(brief_lu(plateau.campaign(cid)))

        m = re.match(r"^/api/campaigns/(\d+)/avatar/([a-z_]+)$", p)
        if m:
            cid, field = int(m.group(1)), m.group(2)
            if field not in plateau.AVATAR_COLS:
                return self.send_err(f"Champ inconnu : {field}", 400)
            c = plateau.campaign(cid)
            if not c:
                return self.send_err("Campagne introuvable", 404)

            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip()
            if ctype == "application/json":
                # Glisser une image depuis une page web ne donne pas de
                # fichier, juste une adresse: le serveur va la chercher.
                data, suffix, err = fetch_image(self.body_json().get("url"))
                if err:
                    return self.send_err(err, 400)
            else:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = 0
                if n <= 0:
                    return self.send_err("Fichier vide.", 400)
                if n > AVATAR_MAX_BYTES:
                    return self.send_err("Image trop lourde (plus de 25 Mo).", 400)
                self._corps_lu = True
                data = self.rfile.read(n)
                suffix = {"image/png": ".png", "image/jpeg": ".jpg",
                          "image/webp": ".webp", "image/gif": ".gif",
                          "image/heic": ".heic", "image/heif": ".heic",
                          "image/tiff": ".tif", "image/bmp": ".bmp"}.get(ctype, ".bin")

            # Tout est converti en PNG redimensionne, quel que soit le
            # format d'entree: c'est ce qui fait marcher les HEIC de
            # l'iPhone, que les navigateurs ne savent pas afficher.
            name, err = save_avatar(data, suffix)
            if err:
                return self.send_err(err, 400)

            old_name = c.get(field) or ""
            plateau.update_campaign(cid, {field: name})
            if old_name and old_name != name:
                try:
                    (AVATARS_DIR / safe_filename(old_name)).unlink()
                except OSError:
                    pass
            return self.send_json({"ok": True, "file": name})

        if p == "/api/open":
            data = self.body_json()
            target = openable(data.get("file"))
            if not target:
                return self.send_err(
                    "Fichier introuvable, ou hors de ton dossier personnel : "
                    f"{data.get('file')}", 404)
            err = (portable.reveler(target) if data.get("reveal")
                   else portable.ouvrir(target))
            if err:
                return self.send_err(err, 500)
            return self.send_json({"ok": True})

        if p == "/api/queue":
            data = self.body_json()
            n = queue_add(data.get("items") or [])
            snap = queue_snapshot()
            snap["added"] = n
            return self.send_json(snap)

        if p == "/api/queue/stop":
            queue_stop()
            return self.send_json(queue_snapshot())

        if p == "/api/queue/clear":
            queue_clear()
            return self.send_json(queue_snapshot())

        if p == "/api/instagram/cle":
            # Brancher un compte : la cle collee depuis le tableau de bord
            # de Meta dit elle-meme a quel compte elle appartient.
            # Une cle d'une app recente peut ouvrir plusieurs comptes.
            try:
                ajoutes = instagram.ajouter(self.body_json().get("cle"))
            except instagram.IGError as e:
                return self.send_err(str(e), 400)
            threading.Thread(target=instagram.tout_relever, kwargs={"force": True},
                             daemon=True).start()
            return self.send_json({"ajoutes": ajoutes, "comptes": instagram.comptes()})
        if p == "/api/instagram/retirer":
            instagram.retirer(self.body_json().get("compte"))
            return self.send_json({"comptes": instagram.comptes()})
        # « PUBLIER » UNE VIDEO SUR INSTAGRAM, MAINTENANT (25/11) : le geste
        # des deals a une video par jour — on filme, le montage sort, on
        # regarde, on clique. Le compte est celui de la campagne ; le clic
        # est l'accord, donc pas besoin d'avoir allume l'envoi automatique
        # en direct. La video reste sur le disque.
        m = re.match(r"^/api/series/([^/]+)/instagram$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            d = self.body_json()
            nom = safe_filename(str(d.get("name") or ""))
            cam = serie_campaign_id(cid)
            ig = instagram.pseudo((plateau.campaign(int(cam)) or {}).get("ig_handle")) if cam else ""
            if not ig or not instagram.compte(ig):
                return self.send_err("Le compte Instagram de la campagne n'est pas branché.", 409)
            deja = load_published().get(nom) or {}
            if deja.get("direct") and deja.get("status") in ("queued", "posted"):
                return self.send_err("Cette vidéo est déjà partie sur Instagram.", 409)
            try:
                publier(cid, nom, channel_id=DIRECT_PREFIXE + ig,
                        caption=str(d.get("legende") or "")[:2200], mode="shareNow",
                        garder=True, maintenant=True)
            except publisher.PublishError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"ok": True, "compte": ig, "serie": serie_detail(cid)})

        if p == "/api/aides":
            # Une aide lue (ou toutes, ou on les remet) : voir `aides_vues`.
            d = self.body_json()
            if d.get("remettre"):
                try:
                    AIDES_FICHIER.unlink()
                except OSError:
                    pass
                return self.send_json({"aides": []})
            return self.send_json({"aides": aides_noter(
                [d.get("vu")] if d.get("vu") else [str(x) for x in (d.get("vues") or [])][:20])})

        if p == "/api/instagram/direct":
            # Allumer ou eteindre la publication directe d'un compte : c'est
            # ce qui decide OU ca part en ligne, donc toujours un clic.
            d = self.body_json()
            try:
                c = direct_basculer(d.get("compte"), bool(d.get("actif")))
            except instagram.IGError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"compte": c, "comptes": instagram.comptes()})
        if p == "/api/instagram/relever":
            if not instagram.branches():
                return self.send_err("Aucun compte Instagram branché", 400)
            threading.Thread(target=instagram.tout_relever, kwargs={"force": True},
                             daemon=True).start()
            return self.send_json({"etat": dict(instagram.etat(), en_cours=True)}, 202)

        if p == "/api/prospects/scruter":
            _REDDIT["t"] = 0.0            # forcer le passage, sans attendre l'heure
            return self.send_json({"nouveaux": tour_reddit(),
                                   "erreur": _REDDIT["erreur"]})

        if p == "/api/classement/publier":
            try:
                n = publier_classement()
            except classement.ClassementError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"lignes": n})

        if p == "/api/publish/relier":
            d = self.body_json()
            try:
                r = publi_relier(d.get("campaign_id"), str(d.get("channel_id") or ""))
            except (ValueError, TypeError) as e:
                return self.send_err(str(e), 400)
            return self.send_json(r)

        if p == "/api/publish/test":
            cfg = publisher.load_config()
            which = (self.body_json().get("what") or "both")
            res = {}
            if which in ("buffer", "both"):
                try:
                    org = publisher.buffer_organization_id(cfg.get("buffer_api_key"))
                    chans = publisher.buffer_channels(cfg.get("buffer_api_key"), org)
                    res["buffer"] = {"ok": True, "organization": org,
                                     "instagram_channels": len(chans)}
                except publisher.PublishError as e:
                    res["buffer"] = {"ok": False, "error": str(e),
                                     "etape": "buffer-cle"}
            if which in ("r2", "both"):
                try:
                    publisher.r2_check(cfg)
                    res["r2"] = {"ok": True}
                except publisher.PublishError as e:
                    msg, etape = r2_explique(str(e))
                    res["r2"] = {"ok": False, "error": msg, "brut": str(e)[:300],
                                 "etape": etape}
            return self.send_json(res)

        if p == "/api/publish":
            data = self.body_json()
            cid = data.get("cid") or ""
            name = data.get("name") or ""
            try:
                rec = publier(cid, name, channel_id=data.get("channel_id"),
                              caption=data.get("caption"),
                              mode=data.get("mode") or "addToQueue",
                              due_at=data.get("due_at"))
            except publisher.PublishError as e:
                return self.send_err(str(e), 400)
            return self.send_json(rec)

        if p == "/api/outputs/sync":
            return self.send_json({"count": sync_all_outputs(),
                                   "dir": str(all_outputs_dir())})

        if p == "/api/outputs/reveal":
            portable.ouvrir(all_outputs_dir())
            return self.send_json({"ok": True})

        # LE TELEPHONE : allumer, eteindre, mettre tout le monde dehors.
        # Reglable d'ICI seulement (l'ordinateur) — jamais depuis le
        # telephone, dont le serveur n'a pas cette route.
        if p == "/api/telephone":
            d = self.body_json()
            telephone.regler(actif=d["actif"] if "actif" in d else None,
                             debrancher=bool(d.get("debrancher")))
            err = tel_appliquer()
            e = tel_etat()
            if err:
                e["erreur"] = err
            return self.send_json(e)

        if p == "/api/acces":
            if INSTALLEE:
                return self.send_err("Not found", 404)
            d = self.body_json()
            action = d.get("action")
            if action not in ("creer", "retirer", "reactiver", "liberer", "supprimer"):
                return self.send_err("Action inconnue", 400)
            try:
                r = acces_appel(action, nom=d.get("nom", ""), code=d.get("code", ""))
            except ValueError as e:
                return self.send_err(str(e), 502)
            if r.get("erreur"):
                return self.send_err(r["erreur"], 400)
            return self.send_json(r)

        # --- L'app installee ------------------------------------------
        if p == "/api/app/maj":
            try:
                app_lancer("maj", lambda dit: maj.preparer(dit))
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json({"ok": True})

        if p == "/api/app/modele":
            if transcription.modele():
                return self.send_json({"ok": True, "deja": True})
            try:
                app_lancer("modele", lambda dit: transcription.telecharger_modele(
                    lambda f: dit(f"{int(f * 100)} %")))
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json({"ok": True})

        if p in ("/api/app/redemarrer", "/api/app/quitter"):
            # Seulement l'app installee : son lanceur relance (code 3) ou
            # s'arrete (code 0). La copie de travail se lance a la main,
            # personne ne la relancerait.
            if not INSTALLEE:
                # La copie de travail n'a pas de lanceur pour la relancer :
                # elle se REMPLACE elle-meme (execv, meme processus, meme
                # fenetre de Terminal). Il le faut depuis le 21/11 : une
                # fonctionnalite construite en Python ne prend qu'au
                # redemarrage.
                if p.endswith("quitter"):
                    return self.send_err("Seulement dans l'app installée", 400)
                threading.Timer(0.4, lambda: os.execv(sys.executable,
                                                      [sys.executable] + sys.argv)).start()
                return self.send_json({"ok": True})
            code = 3 if p.endswith("redemarrer") else 0
            threading.Timer(0.4, lambda: os._exit(code)).start()
            return self.send_json({"ok": True})

        # --- Mes fonctionnalites (`fonctionnalites.py`) ---------------
        # LE NAVIGATEUR DIT CE QU'IL VOIT (22/11) : les erreurs JavaScript
        # et l'etat des bulles de statut, envoyes par la page au chargement.
        # Sert a deboguer un navigateur qu'on n'a pas sous la main (Safari).
        # Ecrit dans `.journal-navigateur.txt` (les donnees), 200 lignes max.
        if p == "/api/diag":
            d = self.body_json()
            ligne = time.strftime("%Y-%m-%d %H:%M:%S ") + json.dumps(d, ensure_ascii=False)[:2000]
            f = ROOT / ".journal-navigateur.txt"
            try:
                vieux = f.read_text("utf-8").splitlines()[-199:] if f.exists() else []
                f.write_text("\n".join(vieux + [ligne]) + "\n", "utf-8")
            except OSError:
                pass
            return self.send_json({"ok": True})

        if p == "/api/app/construire":
            d = self.body_json()
            ok, raison = ia.disponible()
            if not ok:
                return self.send_err(raison, 503)
            demande, fid = str(d.get("demande") or "").strip(), str(d.get("id") or "") or None
            if not demande:
                return self.send_err("Décris ce que tu veux", 400)
            try:
                app_lancer("construire", lambda dit: json.dumps(
                    fonctionnalites.construire(demande, dit, fid), ensure_ascii=False))
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json({"ok": True})

        if p == "/api/app/fonctionnalites/retirer":
            fid = str(self.body_json().get("id") or "")
            try:
                app_lancer("construire", lambda dit: json.dumps(
                    fonctionnalites.retirer(fid, dit), ensure_ascii=False))
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json({"ok": True})

        if p == "/api/app/fonctionnalites/refaire":
            try:
                app_lancer("construire", lambda dit: json.dumps(
                    fonctionnalites.refaire(dit), ensure_ascii=False))
            except ValueError as e:
                return self.send_err(str(e), 409)
            return self.send_json({"ok": True})

        if p == "/api/app/fonctionnalites/annuler":
            try:
                return self.send_json(fonctionnalites.annuler_derniere())
            except fonctionnalites.Erreur as e:
                return self.send_err(str(e), 400)

        if p == "/api/app/claude":
            quoi = (self.body_json().get("quoi") or "")
            if quoi == "connecter":
                # L'installateur OFFICIEL de Claude Code, puis la connexion
                # au compte (le navigateur s'ouvre, la personne se connecte).
                # Deja installe: lancer `claude` suffit, il demande la
                # connexion au premier lancement.
                b = ia.binaire()
                terminal(_sh(b) if b else INSTALLER_CLAUDE)
            elif quoi == "modifier":
                b = ia.binaire()
                if not b:
                    return self.send_err("Connecte Claude d'abord", 400)
                # Claude Code s'ouvre DANS le dossier du code : il y lit
                # CLAUDE.md, qui lui explique l'app.
                terminal(f"{ALLER}{_sh(CODE)} && {_sh(b)}")
            else:
                return self.send_err("Action inconnue", 400)
            return self.send_json({"ok": True})

        if p == "/api/series":
            data = self.body_json()
            name = (data.get("name") or "").strip() or "Nouvelle série"
            slots = data.get("slots") or ["Accroche", "Corps", "Fin"]
            # Campagne de rattachement. Sans elle la serie serait orpheline
            # et n'apparaitrait nulle part sous son deal.
            camp = str(data.get("campaign_id") or "").strip()
            camp = int(camp) if camp.isdigit() and plateau.campaign(int(camp)) else None
            cats = [str(s).strip()[:40] for s in slots if str(s).strip()] or ["Clips"]
            cid = f"{slugify(name)}-{uuid.uuid4().hex[:6]}"

            # Les dossiers sont crees sur le disque et lies tout de suite:
            # l'utilisateur n'a plus qu'a y glisser ses rushes.
            try:
                root, subs = make_serie_folders(name, cats)
            except OSError as e:
                return self.send_err(f"Impossible de créer les dossiers : {e}", 500)

            c = {"id": cid, "name": name[:80],
                 "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
                 "slots": [new_slot(n, p) for n, p in subs],
                 "source_dir": root,
                 "output_dir": make_output_folder(name),
                 "settings": dict(remixer.DEFAULT_SETTINGS,
                                  # Serie parlee: la voix est la bande-son,
                                  # la musique passe dessous a 10 %.
                                  **({"parle": 1, "music_volume_min": 0.1,
                                      "music_volume_max": 0.1}
                                     if data.get("parle") else {})),
                 "campaign_id": camp,
                 "captions": [], "descriptions": []}
            save_serie(c)
            return self.send_json(serie_detail(cid), 201)

        m = re.match(r"^/api/series/([^/]+)/editor/captions$", p)
        if m:
            d = self.body_json() or {}
            try:
                r = editeur_captions(m.group(1), d)
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Captions : {e}", 500)
            return self.send_json(r) if r is not None else self.send_err("Série introuvable", 404)

        m = re.match(r"^/api/series/([^/]+)/editor/apercu$", p)
        if m:
            d = self.body_json()
            try:
                r = editeur_apercu(m.group(1), d or {})
            except Exception as e:                              # noqa: BLE001
                return self.send_err(f"Aperçu : {e}", 500)
            if not r:
                return self.send_err("Rien à dessiner", 400)
            nom, hpx = r
            # `v` casse le cache du navigateur: deux reglages differents
            # peuvent retomber sur le meme nom de fichier.
            return self.send_json({"png": f"/media/editeur/{m.group(1)}/{nom}"
                                          f"?v={int(time.time() * 1000)}",
                                   "h": hpx})

        m = re.match(r"^/api/series/([^/]+)/generate$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            ok, _, msg = remixer.tools_available()
            if not ok:
                return self.send_err(msg, 500)
            count = self.body_json().get("count", 1)
            try:
                count = max(1, min(int(count), 200))
            except (TypeError, ValueError):
                return self.send_err("Nombre invalide", 400)
            cs = load_serie(cid)
            if cs and prise_slot(cs):
                count = len(prises_attente(cid, cs))
                if not count:
                    return self.send_err("Aucune prise en attente — dépose la vidéo du jour.", 409)
            jid, err = start_job(cid, count)
            if not jid:
                return self.send_err(err, 409)
            return self.send_json({"job": jid}, 202)

        # Lie un dossier source: une categorie par sous-dossier.
        # DUPLIQUER une serie (22/11) : la meme recette — categories,
        # durees, textes, consignes, scripts, frise, reglages, video
        # exemple — avec des dossiers de clips NEUFS et vides. Le cas
        # d'usage : refilmer la meme serie dans d'autres habits.
        m = re.match(r"^/api/series/([^/]+)/dupliquer$", p)
        if m:
            src = load_serie(m.group(1))
            if not src:
                return self.send_err("Série introuvable", 404)
            nom = str(self.body_json().get("name") or "").strip()[:80]
            try:
                c = serie_dupliquer(src, nom)
            except OSError as e:
                return self.send_err(f"Copie impossible : {e}", 500)
            return self.send_json(serie_detail(c["id"]), 201)

        m = re.match(r"^/api/series/([^/]+)/link$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            data = self.body_json()
            root = real_dir(data.get("path"))
            if not root:
                return self.send_err(
                    f"Dossier introuvable ou illisible : {data.get('path')}", 400)

            subs = remixer.scan_subfolders(root)
            music_dir = None
            picked = []
            for s in subs:
                # Un sous-dossier qui ne contient que de l'audio devient la
                # source des musiques, pas une categorie de clips.
                if s["audio"] and not s["clips"]:
                    if music_dir is None:
                        music_dir = s["path"]
                    continue
                picked.append(s)

            if not picked:
                if remixer.list_media(root, remixer.VIDEO_EXTS):
                    picked = [{"name": Path(root).name, "path": root}]
                else:
                    return self.send_err(
                        "Ce dossier ne contient ni sous-dossier de clips ni vidéo. "
                        "Crée un sous-dossier par catégorie et mets tes clips dedans.", 400)

            # Un sous-dossier deja lie garde ses reglages (min/max, nom).
            by_path = {s.get("path"): s for s in c["slots"] if s.get("path")}
            slots = []
            for s in picked:
                old = by_path.get(s["path"])
                if old:
                    slots.append(old)
                else:
                    slots.append(new_slot(s["name"][:40], s["path"]))

            c["slots"] = slots
            c["source_dir"] = root
            if music_dir:
                c["music_dir"] = music_dir
            save_serie(c)
            return self.send_json(serie_detail(cid))

        # Ajoute une categorie ET cree son dossier si la serie est liee.
        m = re.match(r"^/api/series/([^/]+)/slots$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            name = (self.body_json().get("name") or "Nouvelle catégorie").strip()[:40]

            root = c.get("source_dir")
            if root and Path(root).is_dir():
                d = Path(root) / folder_name(name, len(c["slots"]) + 1)
                try:
                    d.mkdir(exist_ok=True)
                except OSError as e:
                    return self.send_err(f"Impossible de créer le dossier : {e}", 500)
                c["slots"].append(new_slot(d.name, str(d)))
            else:
                c["slots"].append(new_slot(name))
            save_serie(c)
            return self.send_json(serie_detail(cid))

        # Masque ou demasque un clip. Le fichier ne bouge pas: il sort du
        # tirage, c'est tout. C'est le seul moyen d'ecarter un clip d'un
        # dossier lie, ou l'app ne supprime ni ne deplace jamais rien — et
        # contrairement au X, ca se defait.
        m = re.match(r"^/api/series/([^/]+)/hide$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            b = self.body_json()
            sid = (b.get("slot") or "").strip()
            # On teste le nom BRUT: `safe_filename("")` invente un nom de
            # secours (« fichier-a1b2c3 »), donc il ne peut jamais servir a
            # distinguer « pas de clip fourni » de « clip fourni ».
            brut = str(b.get("name") or "").strip()
            name = safe_filename(brut) if brut else ""
            if not SAFE_ID.match(sid):
                return self.send_err("Catégorie invalide", 400)
            slot = next((s for s in c["slots"] if s["id"] == sid), None)
            if slot is None:
                return self.send_err("Catégorie introuvable", 400)

            # Sans nom de clip, c'est la CATEGORIE entiere qu'on met de
            # cote: elle ne sort plus au tirage, mais elle garde son nom,
            # ses reglages et ses clips. C'est ce que « Retirer » ne sait
            # pas faire — lui, il la supprime.
            if not name:
                if b.get("hidden"):
                    slot["off"] = 1
                else:
                    slot.pop("off", None)
                save_serie(c)
                return self.send_json(serie_detail(cid))
            # Le clip doit exister pour de vrai: sinon `hidden` se remplirait
            # de noms fantomes que plus rien ne viendrait purger.
            base = SERIES_DIR / cid
            if name not in {Path(x).name
                            for x in remixer.slot_clips_all(base, slot)}:
                return self.send_err("Clip introuvable", 404)
            hid = [h for h in (slot.get("hidden") or []) if h != name]
            if b.get("hidden"):
                hid.append(name)
            if hid:
                slot["hidden"] = sorted(hid)
            else:
                slot.pop("hidden", None)   # pas de cle vide dans serie.json
            save_serie(c)
            return self.send_json(serie_detail(cid))

        # Ouvre le dossier de la serie dans le Finder.
        m = re.match(r"^/api/series/([^/]+)/reveal$", p)
        if m:
            c = load_serie(m.group(1))
            if not c:
                return self.send_err("Série introuvable", 404)
            corps = self.body_json()
            which = (corps.get("what") or "source")
            if which == "images":
                target = str(images_dir(c.get("name"), corps.get("mot"), creer=True))
            else:
                target = (c.get("source_dir") if which == "source"
                          else str(remixer.output_dir(SERIES_DIR / c["id"], c)))
            if not target or not Path(target).is_dir():
                return self.send_err("Dossier introuvable", 404)
            err = portable.ouvrir(target)
            if err:
                return self.send_err(err, 500)
            return self.send_json({"ok": True, "path": target})

        m = re.match(r"^/api/series/([^/]+)/unlink$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            for s in c["slots"]:
                s.pop("path", None)
            c.pop("source_dir", None)
            c.pop("music_dir", None)
            save_serie(c)
            return self.send_json(serie_detail(cid))

        m = re.match(r"^/api/jobs/([a-f0-9]+)/stop$", p)
        if m:
            with JOBS_LOCK:
                j = JOBS.get(m.group(1))
                if not j:
                    return self.send_err("Job introuvable", 404)
                j["stop"] = True
                j["message"] = "Arrêt après la vidéo en cours…"
            return self.send_json({"ok": True})

        return self.send_err("Not found", 404)

    def do_PUT(self):
        self._corps_lu = False
        try:
            if self.porte():
                self._put()
        finally:
            self.vider_corps()

    def _put(self):
        u = urlparse(self.path)
        if urlparse(self.path).path == "/api/publish/config":
            data = self.body_json()
            cfg = publisher.load_config()
            if data.get("buffer_api_key"):
                cfg["buffer_api_key"] = str(data["buffer_api_key"]).strip()
            if isinstance(data.get("r2"), dict):
                r2 = cfg.get("r2") or {}
                for k in publisher.R2_CHAMPS:
                    if data["r2"].get(k):
                        r2[k] = publisher.r2_nettoyer(k, data["r2"][k])
                cfg["r2"] = r2
            for k in ("default_channel_id", "default_caption"):
                if k in data:
                    cfg[k] = str(data[k] or "")
            publisher.save_config(cfg)
            return self.send_json(publisher.status(cfg))

        p, q = u.path, parse_qs(u.query)
        # Meme garde que les autres verbes: sans `template.py`, ces
        # routes n'existent pas dans cette copie.
        if tpl is None and p.startswith("/api/templates"):
            return self.send_err("Les templates ne sont pas dans cette version", 404)

        m = re.match(r"^/api/prospects/(\d+)$", p)
        if m:
            data = self.body_json()
            try:
                plateau.juger_prospect(int(m.group(1)), data.get("statut") or "nouveau",
                                       data.get("message"))
            except plateau.PlateauError as e:
                return self.send_err(str(e), 400)
            return self.send_json({"ok": True})

        m = re.match(r"^/api/campaigns/(\d+)$", p)
        if m:
            camp = plateau.campaign(int(m.group(1)))
            if not camp:
                return self.send_err("Campagne introuvable", 404)
            data = self.body_json()
            # `paused` EST UN DRAPEAU, pas un nombre. Les colonnes de
            # campagne sont du TEXTE: un 0 envoye en JSON ressortait en
            # "0", et "0" est VRAI en Python — la campagne restait en
            # pause en croyant avoir ete relancee, sans la moindre erreur.
            # On ne touche pas a `_clean`: ailleurs, 0 est une valeur
            # legitime (un warmup de 0 h, un revenu a 0).
            if "paused" in data:
                data = dict(data)
                data["paused"] = "" if data["paused"] in (0, "0", "", False, None) else "1"
            try:
                plateau.update_campaign(int(m.group(1)), data)
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            # Le dossier de musiques porte le nom de la campagne: il suit le
            # renommage, sinon les fichiers resteraient sous l'ancien nom et
            # la campagne se retrouverait muette sans explication.
            if "name" in data and str(data["name"] or "") != (camp.get("name") or ""):
                renommer_musiques(camp, str(data["name"] or ""))
            return self.send_json({"ok": True})

        # Musique du pot commun d'une campagne. Meme protocole que l'upload
        # d'une serie: le corps de la requete EST le fichier.
        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)$", p)
        if m:
            t = tpl.charger(m.group(1))
            if not t:
                return self.send_err("Template introuvable", 404)
            d = self.body_json()
            if "plans" in d:
                t["plans"] = d["plans"]
            if "nom" in d:
                t["nom"] = (d["nom"] or "").strip() or t.get("nom")
            tpl.ranger(t)
            soucis = tpl.majuscules_origine(m.group(1))
            r = tpl.charger(m.group(1))
            r["soucis"] = soucis
            r["rendus"] = tpl.rendus(m.group(1))
            return self.send_json(r)

        m = re.match(r"^/api/campaigns/(\d+)/music$", p)
        if m:
            cid = m.group(1)
            if not plateau.campaign(int(cid)):
                return self.send_err("Campagne introuvable", 404)
            dest_dir = musique_dir(cid, creer=True)
            name = safe_filename((q.get("name") or [""])[0])
            ext = Path(name).suffix.lower()
            if ext not in remixer.AUDIO_EXTS:
                return self.send_err(f"Format audio non supporté : {ext or '?'}", 415)

            dest = dest_dir / name
            if not within(dest_dir, dest):
                return self.send_err("Chemin refusé", 403)
            stem, i = Path(name).stem, 1
            while dest.exists():
                dest = dest_dir / f"{stem}-{i}{ext}"
                i += 1

            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0:
                return self.send_err("Fichier vide", 400)
            if n > MUSIQUE_MAX_BYTES:
                return self.send_err("Fichier trop lourd (plus de 200 Mo).", 413)

            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                with open(tmp, "wb") as f:
                    remaining = n
                    while remaining > 0:
                        self._corps_lu = True
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise IOError("transfert interrompu")
                        f.write(chunk)
                        remaining -= len(chunk)
                os.replace(str(tmp), str(dest))
            except Exception as e:                              # noqa: BLE001
                tmp.unlink(missing_ok=True)
                return self.send_err(f"Upload échoué : {e}", 500)

            # Une capture d'ecran .mp4 SANS piste audio passerait l'examen
            # de l'extension et ferait echouer tout le lot au montage:
            # `assemble` reference `[2:a]`, un flux qui n'existerait pas.
            # On le refuse ici, ou l'erreur est comprehensible.
            dur, a_du_son = remixer.probe(str(dest))
            if dur <= 0 or not a_du_son:
                dest.unlink(missing_ok=True)
                return self.send_err(
                    f"« {name} » n'a aucune piste audio lisible : "
                    "ce fichier ne peut pas servir de musique.", 415)
            return self.send_json({"ok": True, "name": dest.name})

        m = re.match(r"^/api/videos/(\d+)$", p)
        if m:
            try:
                plateau.update_video(int(m.group(1)), self.body_json())
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/tasks/(\d+)$", p)
        if m:
            d = self.body_json()
            try:
                plateau.update_task(int(m.group(1)), text=d.get("text"),
                                    done=d.get("done"), recurrent=d.get("recurrent"))
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/ideas/(\d+)$", p)
        if m:
            d = self.body_json()
            try:
                plateau.update_idea(int(m.group(1)), text=d.get("text"),
                                    section=d.get("section"))
            except plateau.PlateauError as e:
                return self.send_err(str(e))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/series/([^/]+)$", p)
        if m:
            cid = m.group(1)
            c = load_serie(cid)
            if not c:
                return self.send_err("Série introuvable", 404)
            data = self.body_json()

            if "name" in data:
                c["name"] = (str(data["name"]).strip() or c["name"])[:80]
            if "campaign_id" in data:
                v = str(data["campaign_id"] or "").strip()
                if v and (not v.isdigit() or not plateau.campaign(int(v))):
                    return self.send_err("Campagne introuvable", 400)
                c["campaign_id"] = int(v) if v else None
            if "paused" in data:
                # Serie mise de cote: elle reste entiere, elle sort juste de
                # la file d'attente et passe en gris dans la barre laterale.
                c["paused"] = 1 if data["paused"] else 0
            if "buffer_comptes" in data:
                # Comptes Buffer choisis pour la serie. Liste vide = le
                # compte de sa campagne (voir comptes_serie).
                c["buffer_comptes"] = [str(x) for x in (data["buffer_comptes"] or [])
                                       if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(x))][:10]
            if "images_regles" in data:
                # Chaque declencheur a son dossier, cree tout de suite: le
                # but est de pouvoir y glisser des images avant meme d'avoir
                # genere quoi que ce soit.
                regles = []
                for r in (data["images_regles"] or [])[:40]:
                    mot = str((r or {}).get("mot") or "").strip()[:60]
                    if not mot:
                        continue
                    fin = str((r or {}).get("fin") or "phrase")[:60]
                    if not (fin in ("phrase", "suivant") or fin.startswith("mot:")):
                        fin = "phrase"
                    regle = {"mot": mot, "fin": fin,
                             "dossier": str(images_dir(c.get("name"), mot, creer=True))}
                    # Fonctionnalité ajoutée : position et taille de l'image
                    # de CE mot. Absentes = au-dessus de la tete, taille auto.
                    place = str((r or {}).get("place") or "")
                    if place in remixer.IMAGE_PLACES and place != "tete":
                        regle["place"] = place
                    try:
                        taille = float((r or {}).get("taille") or 0)
                    except (TypeError, ValueError):
                        taille = 0
                    if taille:
                        regle["taille"] = round(min(1.0, max(0.2, taille)), 2)
                    regles.append(regle)
                c["images_regles"] = regles
            if "auto_jour" in data:
                # Videos generees ET envoyees a Buffer chaque jour (boucle_auto).
                try:
                    n = max(0, min(int(data["auto_jour"] or 0), 50))
                except (TypeError, ValueError):
                    return self.send_err("Nombre invalide", 400)
                # D'ABORD solder un changement en attente dont le jour est
                # venu. La promotion ne vivait que dans la boucle de fond:
                # regler le chiffre deux jours de suite ECRASAIT celui de la
                # veille avant qu'il n'ait servi une seule journee. Constate:
                # 23 pose un soir, 26 le lendemain, et la serie tournait
                # toujours a 20.
                _, c = auto_jour_effectif(cid, c)
                # Journee deja lancee: le nouveau chiffre ne s'applique que
                # demain, sinon l'augmenter enverrait la difference tout de
                # suite par-dessus les posts du jour.
                if auto_envoyees_aujourdhui(cid, c):
                    c["auto_demain"] = {"n": n, "depuis": time.strftime("%Y-%m-%d")}
                else:
                    c["auto_jour"] = n
                    c.pop("auto_demain", None)
            if "ref_liens" in data:
                # Les videos de reference COLLEES a la main (20/11) : souvent
                # un lien envoye sur Discord, jamais dans le brief. Juste des
                # liens a rouvrir avant de filmer, sans analyse — l'analyse,
                # c'est « Ajouter la video exemple ».
                liens = []
                for r in (data["ref_liens"] or [])[:30]:
                    u = _lien_ok((r or {}).get("url") if isinstance(r, dict) else r)
                    if u and u not in [x["url"] for x in liens]:
                        liens.append({"url": u})
                if liens: c["ref_liens"] = liens
                else: c.pop("ref_liens", None)
            if "archive" in data:
                if data["archive"]: c["archive"] = 1
                else: c.pop("archive", None)
            if "prise" in data:
                # UNE PRISE PAR VIDEO (22/11) : voir `monter_prises`.
                if data["prise"]:
                    c["prise"] = 1
                    # Une prise de talking head : on l'ENTEND, et ses blancs
                    # sautent. Poses une fois, a l'allumage, et seulement
                    # s'ils n'etaient pas deja regles — on peut les changer.
                    psl = prise_slot(c)
                    if psl is not None:
                        if not psl.get("silences"):
                            psl["silences"] = "tous"
                        if not c.get("settings", {}).get("parle") and "son" not in psl:
                            psl["son"] = True
                else: c.pop("prise", None)
            if "controle" in data:
                # Le controle de Claude apres chaque prise (allume par defaut).
                if data["controle"]: c.pop("controle", None)
                else: c["controle"] = False
            if "prise_refaire" in data:
                # Remonter une prise deja faite (le gabarit a change) : on
                # l'oublie, elle redevient « en attente ». Ses reprises
                # reperees restent — c'est la meme prise.
                (c.get("prises_controle") or {}).pop(str(data["prise_refaire"]), None)
                f = c.get("prises_faites") or {}
                f.pop(str(data["prise_refaire"]), None)
                if f: c["prises_faites"] = f
                else: c.pop("prises_faites", None)
                # Elle sera REECOUTEE : on refait une prise parce que le
                # gabarit ou les precisions ont change, et les precisions
                # decident aussi de ce qui est retire.
                psl = prise_slot(c)
                if psl is not None:
                    ((psl.get("par_clip") or {}).get(str(data["prise_refaire"])) or {}).pop("jete", None)
            if "consignes" in data:
                # Les consignes au monteur (voir `consignes_texte`).
                tc = str(data["consignes"] or "").strip()[:CONSIGNES_MAX]
                if tc: c["consignes"] = tc
                else: c.pop("consignes", None)
            if "prise_notes" in data:
                # Ce que le monteur doit savoir, en clair. Lu deux fois :
                # pour regler le gabarit (`gabarit_regler`) et a chaque
                # prise, pour decider de ce qui est retire.
                t = str(data["prise_notes"] or "").strip()[:2000]
                if t: c["prise_notes"] = t
                else: c.pop("prise_notes", None)
            if "auto_palier" in data:
                # Monter de `pas` par jour jusqu'a `plafond` (`monter_palier`).
                # Le jour de depart est AUJOURD'HUI: le premier cran tombe
                # demain, le chiffre du jour ne bouge pas.
                pl = data["auto_palier"] or {}
                try:
                    pas = max(0, min(int(pl.get("pas") or 0), 50))
                    plaf = max(0, min(int(pl.get("plafond") or 0), 50))
                except (TypeError, ValueError):
                    return self.send_err("Nombre invalide", 400)
                if pas and plaf:
                    c.update(auto_pas=pas, auto_plafond=plaf,
                             auto_palier_jour=time.strftime("%Y-%m-%d"))
                else:
                    for k in ("auto_pas", "auto_plafond", "auto_palier_jour"):
                        c.pop(k, None)
            if "editor" in data:
                # L'EDITEUR. `actif` eteint, rien de tout ca n'est lu a la
                # generation et la serie se comporte comme avant: c'est ce
                # qui permet de le tester sans toucher au mode qui tourne.
                #
                # Un bloc s'accroche a une CATEGORIE et a un decalage, pas
                # a une seconde: la longueur d'une video change de 48 %
                # d'un tirage a l'autre (voir `remixer.editor_fenetre`).
                ed = data["editor"] or {}
                blocs = []
                for b in (ed.get("blocs") or [])[:60]:
                    txt = str((b or {}).get("texte") or "")[:200]
                    if not txt.strip():
                        continue
                    def _bord(k):
                        r = (b.get(k) or {})
                        try:
                            off = max(-60.0, min(float(r.get("off") or 0.0), 60.0))
                        except (TypeError, ValueError):
                            off = 0.0
                        return {"slot": str(r.get("slot") or "")[:64],
                                "off": round(off, 3)}
                    def _num(k, lo, hi, defaut=None):
                        if b.get(k) in (None, ""):
                            return defaut
                        try:
                            return round(max(lo, min(float(b[k]), hi)), 4)
                        except (TypeError, ValueError):
                            return defaut
                    blocs.append({
                        "id": str(b.get("id") or uuid.uuid4().hex[:8])[:32],
                        "texte": txt,
                        "debut": _bord("debut"), "fin": _bord("fin"),
                        "text_y": _num("text_y", 0.0, 1.0),
                        "text_x": _num("text_x", -0.5, 0.5),
                        "caption_size": _num("caption_size", 8, 300),
                        "caption_larg": _num("caption_larg", 0.1, 1.0),
                        "caption_lead": _num("caption_lead", 0, 400),
                        # Le style du texte, choisi PAR BLOC comme dans
                        # CapCut (contour, fond, sans contour). Absent, la
                        # serie decide (`caption_style`).
                        "style": (b.get("style") if b.get("style") in BLOC_STYLES
                                  else None)})
                # Les voix off: un fichier de `voix/`, une ancre, un volume.
                # La duree et l'onde sont gardees pour dessiner la piste
                # sans relire le fichier a chaque ouverture.
                audios = []
                for a in (ed.get("audios") or [])[:60]:
                    a = a or {}
                    fichier = safe_filename(str(a.get("fichier") or ""))
                    if not fichier or not (voix_dir(cid) / fichier).is_file():
                        continue
                    r = a.get("debut") or {}
                    try:
                        off = round(max(-60.0, min(float(r.get("off") or 0.0), 60.0)), 3)
                    except (TypeError, ValueError):
                        off = 0.0
                    ancre = {"slot": str(r.get("slot") or "")[:64], "off": off}
                    try:
                        vol = round(max(0.0, min(float(a.get("volume", 1.0)), 3.0)), 3)
                        dur = round(max(0.0, float(a.get("dur") or 0)), 3)
                    except (TypeError, ValueError):
                        vol, dur = 1.0, 0.0
                    pics = [int(max(0, min(int(x), 100))) for x in (a.get("pics") or [])[:400]
                            if isinstance(x, (int, float))]
                    v = {"id": str(a.get("id") or uuid.uuid4().hex[:8])[:32],
                         "fichier": fichier, "debut": ancre,
                         "volume": vol, "dur": dur, "pics": pics}
                    # Le morceau garde du fichier: rogner une voix off ne
                    # touche jamais au fichier lui-meme.
                    try:
                        e = max(0.0, float(a.get("entree") or 0.0))
                        so = float(a.get("sortie") or 0.0)
                    except (TypeError, ValueError):
                        e, so = 0.0, 0.0
                    if dur:
                        e, so = min(e, dur), min(so, dur)
                    if so and so <= e + 0.1:
                        e, so = 0.0, 0.0
                    if e > 0.001:
                        v["entree"] = round(e, 3)
                    if so and (not dur or so < dur - 0.01):
                        v["sortie"] = round(so, 3)
                    audios.append(v)
                cc = ed.get("captions") or {}
                def _cc(k, lo, hi):
                    try:
                        return round(max(lo, min(float(cc[k]), hi)), 4) if cc.get(k) not in (None, "") else None
                    except (TypeError, ValueError):
                        return None
                caps = {"actif": bool(cc.get("actif")),
                        "voix": cc.get("voix", True) is not False,
                        "clips": cc.get("clips", True) is not False,
                        "mots": int(_cc("mots", 1, 6) or 1),
                        "caption_size": _cc("caption_size", 20, 300),
                        "caption_larg": _cc("caption_larg", 0.2, 1.0),
                        "text_y": _cc("text_y", 0.0, 1.0),
                        "corr": {str(k)[:200]: str(v)[:200]
                                 for k, v in list((cc.get("corr") or {}).items())[:2000]}}
                c["editor"] = {"actif": bool(ed.get("actif")), "blocs": blocs,
                               "audios": audios, "captions": caps}
            if "captions" in data:
                c["captions"] = [str(x)[:200] for x in (data["captions"] or [])][:500]
            if "descriptions" in data:
                # Legendes du post Instagram (a ne pas confondre avec
                # `captions`, qui est le texte incruste dans l'image).
                # Instagram coupe a 2200 caracteres.
                c["descriptions"] = [str(x)[:2200]
                                     for x in (data["descriptions"] or [])
                                     if str(x).strip()][:200]
            if "music_dir" in data:
                md = data["music_dir"]
                if md:
                    d = real_dir(md)
                    if not d:
                        return self.send_err(f"Dossier introuvable : {md}", 400)
                    c["music_dir"] = d
                else:
                    c.pop("music_dir", None)
            if "settings" in data:
                # UN VOLUME CHOISI RESTE CHOISI (24/11) : regle au curseur ou
                # demande au Monteur, il n'est plus remis a celui de la video
                # exemple a chaque « Refaire le montage » (`ia_reglages`).
                if "music_volume_max" in (data["settings"] or {}):
                    c["volume_choisi"] = 1
                avant_regl = dict(c["settings"])
                for k, v in (data["settings"] or {}).items():
                    if k in remixer.DEFAULT_SETTINGS:
                        try:
                            c["settings"][k] = type(remixer.DEFAULT_SETTINGS[k])(v)
                        except (TypeError, ValueError):
                            pass
                # Jamais de ralenti: une vitesse < 1 etirerait le clip pour
                # atteindre la duree demandee, ce qui se voit tout de suite.
                for k in ("speed_min", "speed_max"):
                    if c["settings"].get(k, 1.0) < 1.0:
                        c["settings"][k] = 1.0
                if c["settings"]["speed_max"] < c["settings"]["speed_min"]:
                    c["settings"]["speed_max"] = c["settings"]["speed_min"]
                if not self.headers.get("X-Plateau-Auto"):
                    verrous_noter(c, avant_regl, c["settings"])
            # Ce que la personne redit au Monteur alors que c'est deja le cas
            # (« aucun sous-titre » sur une serie deja sans) : rien ne change,
            # mais c'est un choix, retenu pour les prochains exemples.
            if isinstance(data.get("choisir"), dict) and not self.headers.get("X-Plateau-Auto"):
                for k, v in data["choisir"].items():
                    if k in VERROUS and k in remixer.DEFAULT_SETTINGS:
                        try:
                            v = type(remixer.DEFAULT_SETTINGS[k])(v)
                        except (TypeError, ValueError):
                            continue
                        c.setdefault("choix", {})[k] = v
                        c["settings"][k] = v
            if data.get("choix_oublier") and not self.headers.get("X-Plateau-Auto"):
                for k in data["choix_oublier"] if isinstance(data["choix_oublier"], list) \
                        else [data["choix_oublier"]]:
                    (c.get("choix") or {}).pop(str(k), None)
            if "slots" in data:
                existing = {s["id"]: s for s in c["slots"]}
                out = []
                for s in data["slots"] or []:
                    sid = s.get("id")
                    slot = existing.get(sid) if sid in existing else new_slot("Catégorie")
                    slot = dict(slot)
                    slot["name"] = (str(s.get("name", slot["name"])).strip()
                                    or slot["name"])[:40]
                    if "path" in s:
                        if s["path"]:
                            d = real_dir(s["path"])
                            if not d:
                                return self.send_err(
                                    f"Dossier introuvable : {s['path']}", 400)
                            slot["path"] = d
                        else:
                            slot.pop("path", None)
                    try:
                        slot["min"] = max(0, min(int(s.get("min", slot["min"])), 10))
                        slot["max"] = max(slot["min"], min(int(s.get("max", slot["max"])), 10))
                    except (TypeError, ValueError):
                        pass
                    # Duree cible du clip final, en secondes. 0 = automatique
                    # (rognage en pourcentage).
                    for k in ("dur_min", "dur_max"):
                        if k in s:
                            try:
                                slot[k] = max(0.0, min(float(s[k] or 0), 600.0))
                            except (TypeError, ValueError):
                                slot[k] = 0.0
                    if slot.get("dur_max") and slot.get("dur_min", 0) > slot["dur_max"]:
                        slot["dur_min"] = slot["dur_max"]
                    if "allow_zoom" in s:
                        slot["allow_zoom"] = bool(s["allow_zoom"])
                    # Pas de sous-titres sur cette categorie (son qui
                    # n'est pas une voix: musique).
                    if "sans_st" in s:
                        if s["sans_st"]:
                            slot["sans_st"] = 1
                        else:
                            slot.pop("sans_st", None)
                    # La musique n'entre qu'a partir de cette categorie.
                    # Couper les silences (`remixer.coupes_parole`) : "bords"
                    # (le clip va du premier au dernier mot) ou "tous" (les
                    # pauses du milieu sautent aussi, en jump cut).
                    if "silences" in s:
                        if s["silences"] in remixer.SILENCES:
                            slot["silences"] = s["silences"]
                        else:
                            slot.pop("silences", None)
                    if "musique_ici" in s:
                        if s["musique_ici"]:
                            slot["musique_ici"] = 1
                        else:
                            slot.pop("musique_ici", None)
                    # Fonctionnalité ajoutée : la categorie reprend son plan
                    # de la video exemple (voir `reprise_injecter`).
                    if "reprendre_exemple" in s:
                        if s["reprendre_exemple"]:
                            slot["reprendre_exemple"] = 1
                        else:
                            slot.pop("reprendre_exemple", None)
                    # Zoom et transition de la categorie (`mouvement_slot`
                    # borne tout) : absents de l'envoi = inchanges.
                    if "zoom_anim" in s or "transition" in s or "transition_dur" in s:
                        z = s.get("zoom_anim")
                        mouvement_slot(
                            slot,
                            ((z.get("de") or 1, z.get("a") or 1) if isinstance(z, dict) and z
                             else (1, 1)) if "zoom_anim" in s else None,
                            str(s.get("transition") or "") if "transition" in s else None,
                            s.get("transition_dur") if "transition_dur" in s else None)
                    # Le punch-in alterne a chaque jump cut (`remixer.punch_du_slot`).
                    if "punch_in" in s:
                        pz = remixer.punch_du_slot({"punch_in": s.get("punch_in")})
                        if pz and slot.get("split_role") not in ("haut", "bas", "etape"):
                            slot["punch_in"] = pz
                        else:
                            slot.pop("punch_in", None)
                    # Son du clip garde (la video de fond d'un react).
                    if "son" in s:
                        if s["son"]:
                            slot["son"] = 1
                        else:
                            slot.pop("son", None)
                    # Role dans un split screen: "" (plan plein cadre
                    # avant le split), "haut", "bas" ou "etape" (un texte
                    # et une duree, sans clip). Voir remixer.split_slots.
                    # Combien de secondes un rail du HAUT tient avant de
                    # passer la main au suivant (remixer.relais_du_slot).
                    if "relais" in s:
                        try:
                            rl = float(s["relais"] or 0)
                        except (TypeError, ValueError):
                            rl = 0.0
                        if rl >= 0.3:
                            slot["relais"] = round(min(rl, 600.0), 2)
                        else:
                            slot.pop("relais", None)
                    if "split_role" in s:
                        r = str(s["split_role"] or "")
                        if r in ("haut", "bas", "etape"):
                            slot["split_role"] = r
                        else:
                            slot.pop("split_role", None)
                        # Une etape n'a PAS de clip: son dossier n'a aucune
                        # raison d'exister et huit dossiers vides a cote des
                        # deux vrais font croire qu'il faut les remplir. On
                        # ne retire que le lien, et le dossier seulement
                        # s'il est VIDE — jamais un clip sans demande.
                        if r == "etape" and slot.get("path"):
                            d = slot.pop("path")
                            try:
                                if not os.listdir(d):
                                    os.rmdir(d)
                            except OSError:
                                pass
                    # Reperes de calage, PAR CLIP et pas par categorie:
                    # {"<fichier>": {"ancre": s, "coupes": [s], "depart": s}}.
                    # Voir remixer.repere -- l'instant du score n'est pas au
                    # meme endroit d'un match a l'autre.
                    if "sync" in s:
                        marques = {}
                        for nom, v in (s["sync"] or {}).items():
                            if not isinstance(v, dict):
                                continue
                            e = {}
                            for k in ("ancre", "depart"):
                                if k in v:
                                    try:
                                        e[k] = max(0.0, min(float(v[k]), 3600.0))
                                    except (TypeError, ValueError):
                                        pass
                            cs = v.get("coupes")
                            if cs is not None:
                                if not isinstance(cs, list):
                                    cs = [cs]
                                vals = []
                                for x in cs:
                                    try:
                                        vals.append(max(0.0, min(float(x), 3600.0)))
                                    except (TypeError, ValueError):
                                        pass
                                if vals:
                                    e["coupes"] = sorted(vals)
                            # Les etapes calees (posees par `ia_calage`) :
                            # l'ecran ne les envoie pas, on GARDE celles
                            # qui sont la — sinon enregistrer les
                            # categories les effacait sans rien dire.
                            et = v.get("etapes") if "etapes" in v else \
                                ((slot.get("sync") or {}).get(nom) or {}).get("etapes")
                            if isinstance(et, list) and et:
                                try:
                                    e["etapes"] = [round(max(0.0, min(float(x), 3600.0)), 2)
                                                   for x in et][:40]
                                except (TypeError, ValueError):
                                    pass
                            if e:
                                marques[str(nom)[:200]] = e
                        for nom, v in (slot.get("sync") or {}).items():
                            if isinstance(v, dict) and v.get("etapes") and nom not in marques:
                                marques[nom] = {"etapes": v["etapes"]}
                        if marques:
                            slot["sync"] = marques
                        else:
                            slot.pop("sync", None)
                    # « Garder au complet »: chaque clip de la categorie
                    # passe en entier (entre SON debut et SA fin, voir
                    # `par_clip`), quelle que soit la duree reglee.
                    if "complet" in s:
                        if s["complet"]:
                            slot["complet"] = 1
                        else:
                            slot.pop("complet", None)
                    # Reglages PAR CLIP, ranges sous le nom du fichier comme
                    # les reperes de sync: les clips d'une categorie ne se
                    # valent pas — l'un a une fin ratee, l'autre est trop
                    # lent. Voir remixer.clip_regl.
                    if "par_clip" in s:
                        regl = {}
                        for nom, v in (s["par_clip"] or {}).items():
                            if not isinstance(v, dict):
                                continue
                            e = {}
                            for k, lo, hi in (("debut", 0.0, 3600.0), ("fin", 0.0, 3600.0),
                                              ("vitesse", 0.25, 4.0), ("volume", 0.0, 3.0)):
                                if v.get(k) is not None:
                                    try:
                                        e[k] = round(max(lo, min(float(v[k]), hi)), 3)
                                    except (TypeError, ValueError):
                                        pass
                            if e.get("debut") is not None and e.get("fin") is not None \
                                    and e["fin"] <= e["debut"] + 0.1:
                                e.pop("fin")
                            if v.get("son") is not None:
                                e["son"] = bool(v["son"])
                            if v.get("miroir"):
                                e["miroir"] = True
                            cd = v.get("cadre")
                            if isinstance(cd, dict):
                                try:
                                    z = max(1.0, min(float(cd.get("z") or 1), 5.0))
                                    x = max(-1.0, min(float(cd.get("x") or 0), 1.0))
                                    y = max(-1.0, min(float(cd.get("y") or 0), 1.0))
                                    if z > 1.001 or abs(x) > 0.001 or abs(y) > 0.001:
                                        e["cadre"] = {"z": round(z, 3), "x": round(x, 4),
                                                      "y": round(y, 4)}
                                except (TypeError, ValueError):
                                    pass
                            if e:
                                regl[str(nom)[:200]] = e
                        if regl:
                            slot["par_clip"] = regl
                        else:
                            slot.pop("par_clip", None)
                    # Categorie incrustee: son clip n'est pas un plan du
                    # montage, il est detoure et pose par-dessus la video.
                    if "incrust" in s:
                        if s["incrust"]:
                            slot["incrust"] = 1
                        else:
                            slot.pop("incrust", None)
                    # Fonctionnalité ajoutée : categorie « réaction fond
                    # vert » — ses clips sont detoures (chromakey) et poses
                    # en petit sur la video principale (voir remixer.generate).
                    if "reaction_vert" in s:
                        if s["reaction_vert"]:
                            slot["reaction_vert"] = 1
                        else:
                            slot.pop("reaction_vert", None)
                    # Fonctionnalité ajoutée : accroche AU-DESSUS DE LA TETE
                    # (split, premier rail du haut). La valeur est la taille
                    # du texte ; 0 = l'accroche reste dans la bande.
                    if "accroche_tete" in s:
                        try:
                            v = int(float(s["accroche_tete"] or 0))
                        except (TypeError, ValueError):
                            v = 0
                        if v > 0:
                            slot["accroche_tete"] = max(20, min(v, 300))
                        else:
                            slot.pop("accroche_tete", None)
                    # La tete incrustee se montre sur CETTE categorie.
                    if "incrust_sur" in s:
                        if s["incrust_sur"] and not slot.get("incrust"):
                            slot["incrust_sur"] = 1
                        else:
                            slot.pop("incrust_sur", None)
                    # Miroir horizontal, propre a la categorie.
                    if "flip" in s:
                        if s["flip"]:
                            slot["flip"] = 1
                        else:
                            slot.pop("flip", None)   # pas de cle inutile
                    # Vitesse propre a la categorie. 0 = suivre la serie.
                    # Bornee a [1, 4]: jamais de ralenti.
                    for k in ("speed_min", "speed_max"):
                        if k in s:
                            try:
                                val = float(s[k] or 0)
                            except (TypeError, ValueError):
                                val = 0.0
                            slot[k] = 0.0 if val <= 0 else max(1.0, min(val, 4.0))
                    if slot.get("speed_max") and slot.get("speed_min", 0) > slot["speed_max"]:
                        slot["speed_min"] = slot["speed_max"]
                    if s.get("text_pos") in remixer.captions.POSITIONS:
                        slot["text_pos"] = s["text_pos"]
                    # Ce qu'il faut filmer pour cette categorie (ecrit par
                    # l'IA a la creation, corrigeable a la main). Lu par le
                    # tri, qui s'en sert pour reconnaitre un clip.
                    if "consigne" in s:
                        t = str(s["consigne"] or "").strip()[:600]
                        if t:
                            slot["consigne"] = t
                        else:
                            slot.pop("consigne", None)
                    # Le script MOT POUR MOT de la categorie (20/11), sous
                    # la consigne : ce qu'on dit en filmant. Meme regle.
                    if "script" in s:
                        t = str(s["script"] or "").strip()[:1500]
                        if t:
                            slot["script"] = t
                        else:
                            slot.pop("script", None)
                    if "captions" in s:
                        slot["captions"] = [str(x)[:300]
                                            for x in (s["captions"] or []) if str(x).strip()][:200]
                    out.append(slot)
                if out:
                    # Les dossiers des slots supprimes sont conserves sur
                    # disque: on ne detruit jamais des clips sans demande.
                    c["slots"] = out
            save_serie(c)
            return self.send_json(serie_detail(cid))

        # UNE IMAGE POUR LE MONTEUR (01/12, « dans precisions pour le monteur
        # faut que je puisse ajouter des images et qu'il les analyse ») :
        # une capture de ce qu'on veut, un logo a poser, un exemple de
        # sous-titres. Le corps EST le fichier ; il est ramene en JPEG de
        # 1600 px au plus (ce que Claude lit bien) dans `precisions/` de la
        # serie, et part avec le prochain message (`/api/ia/agent`, `images`).
        m = re.match(r"^/api/series/([^/]+)/precision-image$", p)
        if m:
            cid = m.group(1)
            if not serie_path(cid):
                return self.send_err("Série introuvable", 404)
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 30 * 1024 * 1024:
                return self.send_err("Image vide ou trop lourde (30 Mo au plus)", 400)
            self._corps_lu = True
            data, reste = bytearray(), n
            while reste > 0:
                bout = self.rfile.read(min(1024 * 1024, reste))
                if not bout:
                    return self.send_err("Envoi interrompu", 400)
                data += bout
                reste -= len(bout)
            try:
                nom = precision_image(cid, bytes(data), (q.get("name") or [""])[0])
            except ValueError as e:
                return self.send_err(str(e), 415)
            return self.send_json({"ok": True, "name": nom})

        # Upload en flux brut: le corps de la requete EST le fichier.
        m = re.match(r"^/api/series/([^/]+)/upload$", p)
        if m:
            cid = m.group(1)
            base = serie_path(cid)
            if not base:
                return self.send_err("Série introuvable", 404)

            kind = (q.get("kind") or ["clip"])[0]
            name = safe_filename((q.get("name") or [""])[0])
            ext = Path(name).suffix.lower()
            # Tout depot qui ARRIVE est note (24/11) : « j'arrive meme pas a
            # mettre des clips » sans une ligne ici, c'est que le navigateur
            # n'a rien envoye — la panne est dans la page, pas dans la route.
            journal_depot(cid, kind, name, self.headers.get("Content-Length"))

            if kind == "music":
                if ext not in remixer.AUDIO_EXTS:
                    return self.send_err(f"Format audio non supporté: {ext or '?'}", 415)
                dest_dir = base / "music"
            elif kind == "voix":
                # Une voix off de l'editeur. Pas dans `music/`: la musique
                # est tiree au sort, une voix off est posee a un endroit.
                if ext not in remixer.AUDIO_EXTS:
                    return self.send_err(f"Format audio non supporté: {ext or '?'}", 415)
                dest_dir = voix_dir(cid)
            else:
                sid = (q.get("slot") or [""])[0]
                if not SAFE_ID.match(sid or ""):
                    return self.send_err("Catégorie invalide", 400)
                if ext not in remixer.VIDEO_EXTS:
                    return self.send_err(f"Format vidéo non supporté: {ext or '?'}", 415)
                cc = load_serie(cid) or {"slots": []}
                slot = next((s for s in cc["slots"] if s["id"] == sid), None)
                # UN DOSSIER LIE N'EST INTOUCHABLE QUE S'IL EST A L'UTILISATEUR.
                # La regle protege un dossier de Drive ou d'un disque externe,
                # ou l'app ne doit ni supprimer ni deplacer quoi que ce soit.
                # Mais toute serie creee par l'app a des dossiers lies — sous
                # `clips/`, crees par `make_serie_folders` — et refuser d'y
                # deposer un fichier rendait l'editeur inutilisable: on ne
                # pouvait remplir aucun nouveau projet sans passer par le
                # Finder. AJOUTER un fichier dans un dossier de `clips/`,
                # c'est ce que l'utilisateur ferait a la main; seuls la
                # suppression et le deplacement restent interdits.
                if slot and slot.get("path"):
                    lie = Path(slot["path"])
                    if not (lie.is_dir() and within(CLIPS_DIR, lie)):
                        return self.send_err(
                            "Cette catégorie lit un dossier lié. Ajoute le fichier "
                            "directement dans ce dossier — l'app le verra tout de suite.", 409)
                    dest_dir = lie
                else:
                    dest_dir = base / "slots" / sid

            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / name
            # On verifie qu'on reste DANS le dossier de destination, pas dans
            # celui de la serie: un dossier lie vit sous `clips/` et la garde
            # d'avant (`within(base, ...)`) le refusait a coup sur. Le nom est
            # deja passe par `safe_filename`, et `dest_dir` est soit sous la
            # serie, soit un dossier de `clips/` verifie plus haut.
            if not within(dest_dir, dest):
                return self.send_err("Chemin refusé", 403)

            stem, i = Path(name).stem, 1
            while dest.exists():
                dest = dest_dir / f"{stem}-{i}{ext}"
                i += 1

            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return self.send_err("Fichier vide", 400)

            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                with open(tmp, "wb") as f:
                    remaining = n
                    while remaining > 0:
                        self._corps_lu = True
                        chunk = self.rfile.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise IOError("transfert interrompu")
                        f.write(chunk)
                        remaining -= len(chunk)
                os.replace(str(tmp), str(dest))
            except Exception as e:                              # noqa: BLE001
                tmp.unlink(missing_ok=True)
                return self.send_err(f"Upload échoué: {e}", 500)

            if kind == "voix":
                dur, _ = remixer.probe(str(dest))
                if dur <= 0:
                    dest.unlink(missing_ok=True)
                    return self.send_err(f"« {name} » n'est pas un son lisible par ffmpeg.", 415)
                return self.send_json({"ok": True, "name": dest.name,
                                       "dur": round(dur, 3), "pics": voix_pics(dest)})

            if kind != "music":
                dur, _ = remixer.probe(str(dest))
                if dur <= 0:
                    dest.unlink(missing_ok=True)
                    return self.send_err(
                        f"« {name} » n'est pas une vidéo lisible par ffmpeg.", 415)
                remixer.make_thumbnail(str(dest),
                                       str(base / "thumbs" / (dest.name + ".jpg")))

            return self.send_json({"ok": True, "name": dest.name})

        return self.send_err("Not found", 404)

    def do_DELETE(self):
        self._corps_lu = False
        try:
            if self.porte():
                self._delete()
        finally:
            self.vider_corps()

    def _delete(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        # Une seule garde pour TOUTES les routes de l'atelier, plutot
        # qu'une par route: sans `template.py`, elles n'existent pas.
        if tpl is None and (p.startswith("/api/templates")
                            or p.startswith("/media/tplapercu")
                            or p.startswith("/media/template")):
            return self.send_err("Les templates ne sont pas dans cette version", 404)

        m = re.match(r"^/api/campaigns/(\d+)$", p)
        if m:
            # Les videos sont conservees (ON DELETE SET NULL): un deal qui
            # se termine ne doit pas effacer son historique de publication.
            plateau.delete_campaign(int(m.group(1)))
            return self.send_json({"ok": True})

        # Retirer le brief sans toucher a la campagne: un deal dont le
        # brief change de source repart de zero sans etre recree.
        m = re.match(r"^/api/campaigns/(\d+)/brief$", p)
        if m:
            cid = int(m.group(1))
            if not plateau.campaign(cid):
                return self.send_err("Campagne introuvable", 404)
            plateau.update_campaign(cid, {"brief_url": "", "brief_json": "",
                                          "brief_at": ""})
            return self.send_json({"ok": True})

        # Un montage en particulier. Avant le template lui-meme, sinon le
        # motif plus court avalerait ce chemin.
        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)/rendus/(.+)$", p)
        if m:
            tid, nom = m.group(1), unquote(m.group(2))
            if not tpl.charger(tid):
                return self.send_err("Template introuvable", 404)
            if not tpl.supprimer_rendu(tid, nom):
                return self.send_err("Vidéo introuvable", 404)
            return self.send_json({"ok": True})

        m = re.match(r"^/api/templates/([A-Za-z0-9_-]+)$", p)
        if m:
            return self.send_json({"ok": tpl.supprimer(m.group(1))})

        m = re.match(r"^/api/campaigns/(\d+)/music$", p)
        if m:
            d = musique_dir(m.group(1))
            if not d:
                return self.send_err("Campagne introuvable", 404)
            f = d / safe_filename((q.get("name") or [""])[0])
            if not within(d, f):
                return self.send_err("Chemin refusé", 403)
            f.unlink(missing_ok=True)
            return self.send_json({"ok": True})

        m = re.match(r"^/api/videos/(\d+)$", p)
        if m:
            plateau.delete_video(int(m.group(1)))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/tasks/(\d+)$", p)
        if m:
            plateau.delete_task(int(m.group(1)))
            return self.send_json({"ok": True})

        m = re.match(r"^/api/ideas/(\d+)$", p)
        if m:
            plateau.delete_idea(int(m.group(1)))
            return self.send_json({"ok": True})

        if p == "/api/outputs":
            return self.send_json({"ok": True, "deleted": purge_outputs()})

        m = re.match(r"^/api/series/([^/]+)/outputs$", p)
        if m:
            if not serie_path(m.group(1)):
                return self.send_err("Série introuvable", 404)
            return self.send_json({"ok": True,
                                   "deleted": purge_outputs(m.group(1))})

        m = re.match(r"^/api/series/([^/]+)$", p)
        if m:
            cid = m.group(1)
            base = serie_path(cid)
            if not base:
                return self.send_err("Série introuvable", 404)
            c = load_serie(cid)
            od = Path(remixer.output_dir(base, c))
            # Lu AVANT tout effacement: series_sharing_output relit les
            # serie.json (celui-ci compris, pour s'exclure), own_outputs
            # relit les lignes du pipeline que forget_series va retirer.
            partage = series_sharing_output(cid, od)
            a_elle = own_outputs(cid, od) if partage else []
            shutil.rmtree(str(base), ignore_errors=True)
            # Le dossier de sortie vit hors de la serie: il faut le
            # retirer explicitement. Les clips sources, eux, ne sont
            # jamais touches.
            #
            # Sauf s'il est partage avec une autre serie (meme nom, creee
            # avant que les dossiers soient numerotes): le rmtree effacait
            # alors les videos de l'autre. On ne retire que les fichiers
            # que le pipeline attribue a celle-ci, et le dossier reste.
            if partage:
                for f in a_elle:
                    try:
                        f.unlink()
                    except OSError:
                        pass
                sync_all_outputs()
            elif within(OUTPUT_DIR, od):
                shutil.rmtree(str(od), ignore_errors=True)
            # Les lignes du pipeline suivent les fichiers. Sans ca, les
            # videos de la serie restaient dans la liste, le calendrier et
            # le compteur « pretes a poster » en pointant vers des .mp4
            # effaces. forget_series met de cote celles deja postees: on
            # supprime une recette de montage, pas un historique.
            try:
                plateau.forget_series(cid)
            except Exception:                                   # noqa: BLE001
                pass
            return self.send_json({"ok": True})

        m = re.match(r"^/api/series/([^/]+)/file$", p)
        if m:
            cid = m.group(1)
            base = serie_path(cid)
            if not base:
                return self.send_err("Série introuvable", 404)
            kind = (q.get("kind") or [""])[0]
            name = safe_filename((q.get("name") or [""])[0])

            if kind == "output":
                od = Path(remixer.output_dir(base, load_serie(cid)))
                target = od / name
                if not within(od, target):
                    return self.send_err("Chemin refusé", 403)
                Path(target).unlink(missing_ok=True)
                Path(base / "thumbs" / (name + ".jpg")).unlink(missing_ok=True)
                # Sans ca la ligne du pipeline (table videos) survit au
                # fichier: elle reste affichee "Prete", avec un lien mort.
                # purge_outputs() (Tout supprimer) le fait deja; le X a
                # l'unite doit se comporter pareil.
                try:
                    v = plateau.video_by_path(str(target))
                    if v:
                        plateau.delete_video(v["id"])
                except Exception:                               # noqa: BLE001
                    pass
                sync_all_outputs()
                return self.send_json({"ok": True})
            elif kind == "music":
                target, thumb = base / "music" / name, None
            elif kind == "clip":
                sid = (q.get("slot") or [""])[0]
                if not SAFE_ID.match(sid or ""):
                    return self.send_err("Catégorie invalide", 400)
                cc = load_serie(cid) or {"slots": []}
                slot = next((s for s in cc["slots"] if s["id"] == sid), None)
                if not slot:
                    return self.send_err("Catégorie introuvable", 404)
                # LE « × » D'UN CLIP (23/11, « ajoute un x pour supprimer
                # les clips »). Toute serie creee par l'app a ses dossiers
                # lies SOUS clips/ : refuser d'y supprimer laissait le
                # bouton absent partout. Dans clips/, c'est notre dossier —
                # le clip part a la CORBEILLE, jamais efface pour de bon.
                # Un dossier lie AILLEURS (Drive, disque externe) reste
                # intouchable : c'est lui que la regle protege.
                lie = Path(slot["path"]) if slot.get("path") else None
                if lie and not within(CLIPS_DIR, lie):
                    return self.send_err(
                        "Ce clip vit dans un dossier lié hors du plateau : l'app ne le "
                        "supprimera pas. Retire-le depuis le Finder.", 409)
                racine = lie if lie else base / "slots" / sid
                target = racine / name
                if not within(racine, target):
                    return self.send_err("Chemin refusé", 403)
                ou = portable.a_la_corbeille(
                    target, ROOT / "_corbeille" / safe_filename(cc.get("name") or cid))
                if not ou and Path(target).exists():
                    return self.send_err("Impossible de retirer ce clip", 500)
                Path(base / "thumbs" / (name + ".jpg")).unlink(missing_ok=True)
                return self.send_json({"ok": True, "ou": ou})
            else:
                return self.send_err("Type inconnu", 400)

            if not within(base, target):
                return self.send_err("Chemin refusé", 403)
            Path(target).unlink(missing_ok=True)
            if thumb:
                Path(thumb).unlink(missing_ok=True)
            return self.send_json({"ok": True})

        return self.send_err("Not found", 404)


class Serveur(ThreadingHTTPServer):
    # Un navigateur qui ferme une connexion (onglet ferme, video
    # arretee, page rechargee) n'est pas une panne : sans ca, chaque
    # fermeture ecrivait quinze lignes de « Traceback » dans le
    # journal — 38 sur la seule soiree du 22/11, et c'est ce journal
    # que le lanceur montre quand l'app ne demarre pas.
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError,
                                          ConnectionAbortedError, TimeoutError)):
            return
        super().handle_error(request, client_address)


# ------------------------------------------------------------------
# LE PLATEAU SUR LE TELEPHONE (23/11)
# ------------------------------------------------------------------
# On filme avec son telephone : les clips et la prise du jour partent de
# la, et c'est la qu'on veut la video montee pour la poster. Le telephone
# a donc SON serveur (`HandlerTel`, un second port, ouvert sur le wifi) et
# SA page (`web/telephone.html`). Qui entre : voir `telephone.py`.
#
# CE SERVEUR N'EST PAS LE PLATEAU EN PLUS PETIT. Le plateau connait les
# mots de passe des comptes, publie sur Buffer et fait ecrire du code a
# Claude ; rien de ca ne doit etre a un code a six chiffres du wifi. Le
# telephone n'a donc qu'une LISTE FERMEE de gestes : voir les series et
# quoi filmer, deposer des clips, lancer un tri ou un montage, recuperer
# les videos. Chaque geste est REECRIT vers la route du plateau qui le
# fait deja (memes gardes, aucune route qui ecrive en plus) ; ce que le
# telephone LIT passe par `tel_series` / `tel_serie`, qui choisissent les
# champs un par un — une liste blanche, pas la fiche de la serie moins
# deux cles. Pour ajouter un geste au telephone, on l'ajoute a cette
# liste ; on n'ouvre jamais une route du plateau « telle quelle ».

TEL = {"srv": None, "port": 0}
# CE QUE LE TELEPHONE A DEMANDE, en memoire seulement (les 60 dernieres
# lignes). Le serveur du plateau ne journalise rien ; ici il le faut : au
# premier essai sur un vrai telephone (23/11) l'ecran restait blanc, et
# rien ne disait si le telephone avait seulement atteint l'ordinateur.
# Lu par l'ordinateur dans `/api/telephone` (`vus`). Ni le code ni le
# jeton n'y passent : le code est dans le corps, le jeton dans un en-tete.
TEL_VUS = collections.deque(maxlen=60)
TEL_VERROU = threading.Lock()
TEL_ID = r"([a-z0-9][a-z0-9-]{0,63})"          # le meme motif que SAFE_ID


def tel_appliquer():
    """Met le port du telephone dans l'etat demande par `telephone.json`.
    -> "" ou la raison pour laquelle il n'a pas pu s'ouvrir."""
    with TEL_VERROU:
        veut = telephone.etat()["actif"]
        if veut and not TEL["srv"]:
            # Toujours le meme port quand il est libre : l'icone posee sur
            # l'ecran d'accueil du telephone pointe dessus.
            port = free_port(PORT + 1, "0.0.0.0")
            try:
                srv = Serveur(("0.0.0.0", port), HandlerTel)
            except OSError as e:
                return f"Le port {port} ne s'ouvre pas : {e}"
            TEL.update(srv=srv, port=port)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        elif not veut and TEL["srv"]:
            srv = TEL["srv"]
            TEL.update(srv=None, port=0)
            # `shutdown` attend la fin de la boucle : jamais depuis le fil
            # qui la fait tourner — ici on est sur le serveur du plateau.
            srv.shutdown()
            srv.server_close()
    return ""


def tel_etat():
    """Ce que l'ORDINATEUR affiche : ou aller, avec quel code."""
    e = telephone.etat()
    port = TEL["port"]
    ouvert = bool(e["actif"] and TEL["srv"])
    ip = telephone.adresse_ip() if ouvert else ""
    nom = telephone.nom_local() if ouvert else ""
    adresses = [f"{h}:{port}" for h in (nom, ip) if h]
    return {"actif": e["actif"], "ouvert": ouvert, "telephones": e["telephones"],
            "code": e["code"] if ouvert else "", "adresses": adresses,
            # Le QR porte le code dans le FRAGMENT : il ne part pas au
            # serveur dans l'adresse, la page le lit et le poste.
            "lien": f"http://{adresses[0]}/#{e['code']}" if adresses else "",
            "sans_reseau": ouvert and not ip,
            # L'heure de la derniere requete venue d'un AUTRE appareil. Le
            # premier essai (23/11) donnait un ecran blanc sur le telephone
            # et rien ne disait, cote ordinateur, qu'il n'etait jamais
            # arrive jusqu'ici (autre wifi, VPN, routeur qui isole).
            "vu": next((v[0] for v in reversed(TEL_VUS)
                        if v[1] not in ("127.0.0.1", ip)), "") if ouvert else "",
            "vus": list(TEL_VUS)[-30:]}


def tel_series():
    """La liste des series, rangee par campagne. Des NOMS et des compteurs."""
    camps = {}
    for st in ("", "onbo"):
        for c in plateau.campaigns(st):
            camps[c["id"]] = c
    out = []
    for s in list_series():
        c = camps.get(s.get("campaign_id")) or {}
        out.append({"id": s["id"], "nom": s["name"],
                    "campagne": c.get("name") or "", "campagne_id": c.get("id") or 0,
                    "pause": 1 if (c.get("paused") or s.get("paused")) else 0,
                    "mode": "spot" if s.get("prise") else "remix",
                    "clips": s["clips"], "videos": s["outputs"],
                    "cover": s.get("cover") or ""})
    out.sort(key=lambda x: (x["pause"], not x["campagne"], x["campagne"].lower(), x["nom"].lower()))
    return out


def tel_campagnes():
    """Les campagnes : un identifiant, un NOM, en pause ou non. Rien d'autre
    — c'est la table qui porte les mots de passe des comptes."""
    out = []
    for st in ("", "onbo"):
        for c in plateau.campaigns(st):
            out.append({"id": c["id"], "nom": c.get("name") or "",
                        "pause": 1 if c.get("paused") else 0})
    out.sort(key=lambda x: (x["pause"], x["nom"].lower()))
    return out


def interne(methode, chemin, corps=None, auto=False):
    """Une requete AU PLATEAU faite de l'INTERIEUR, par la route de
    l'interface : memes gardes, meme code, aucune route qui ecrive en plus.
    -> (statut, reponse JSON).

    Sert au telephone. Un geste comme « nouvelle serie on the spot » est
    deux requetes de l'interface (creer, puis poser `prise`), et les
    changements du Monteur sont une liste de requetes que l'ecran de
    l'ordinateur execute lui-meme ; le telephone n'a pas ces routes, donc
    c'est le SERVEUR qui les joue pour lui, apres avoir choisi lesquelles.
    Un gestionnaire sans socket : le corps est lu dans une memoire, la
    reponse ecrite dans une autre. `porte()` n'est pas appelee — c'est a
    l'appelant d'avoir decide que la requete est permise."""
    h = Handler.__new__(Handler)
    data = json.dumps(corps if corps is not None else {}).encode("utf-8")
    h.rfile, h.wfile = io.BytesIO(data), io.BytesIO()
    h.path, h.command = chemin, methode
    h.headers = email.message.Message()
    h.headers["Content-Length"] = str(len(data))
    # Une requete que personne n'a demandee (lecture d'un exemple, controle
    # d'une prise) : elle ne compte pas comme un choix de la personne.
    if auto:
        h.headers["X-Plateau-Auto"] = "1"
    h.request_version = "HTTP/1.1"
    h.requestline = f"{methode} {chemin} HTTP/1.1"
    h.client_address = ("127.0.0.1", 0)
    h.close_connection = True
    h._corps_lu = False
    {"POST": Handler._post, "PUT": Handler._put}[methode](h)
    brut = h.wfile.getvalue()
    tete, _, suite = brut.partition(b"\r\n\r\n")
    try:
        statut = int(tete.split(b" ", 2)[1])
    except (IndexError, ValueError):
        statut = 500
    try:
        return statut, json.loads(suite.decode("utf-8"))
    except ValueError:
        return statut, {}


def url_publique(url):
    """Le lien mene-t-il bien SUR INTERNET ? Le lien d'un brief est lu par
    l'ordinateur : venu du telephone, il ne doit pas pouvoir lui faire lire
    une adresse de la maison — ni surtout le plateau lui-meme, qui repond a
    127.0.0.1 avec les mots de passe des comptes."""
    u = urlparse(str(url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except OSError:
        return False
    for i in infos:
        try:
            a = ipaddress.ip_address(i[4][0].split("%")[0])
        except ValueError:
            return False
        if a.is_private or a.is_loopback or a.is_link_local or a.is_reserved or a.is_multicast:
            return False
    return bool(infos)


def ia_attendre(jid):
    """Attend la fin d'une tache de l'IA (depuis une autre tache)."""
    while True:
        time.sleep(0.7)
        with IA_LOCK:
            j = dict(IA_JOBS.get(jid) or {"status": "error", "error": "Tâche perdue"})
        if j["status"] == "done":
            return j["result"]
        if j["status"] == "error":
            raise ValueError(j.get("error") or "Erreur")


# La derniere photo prise avant un changement fait DU TELEPHONE, par serie :
# c'est ce que « Annuler » remet.
TEL_PHOTOS = {}


def tel_appliquer_changements(sid, changements):
    """Joue pour le telephone ce que le Monteur a decide — SEULEMENT ce qui
    touche au montage de CETTE serie. Ce qui part en ligne (envoi auto
    Buffer), une pause, la paie ou une autre serie reste a faire sur
    l'ordinateur, et on le dit. -> {"faits", "laisses", "generer"}."""
    faits, laisses, a_jouer, generer = [], [], [], 0
    base = f"/api/series/{sid}"
    for ch in changements or []:
        reqs = ch.get("requetes") or []
        txt = str(ch.get("texte") or "")
        if ch.get("erreur") or ch.get("confirmer") or not reqs:
            laisses.append(txt)
            continue
        if all(q.get("m") == "GENERER" and q.get("serie") == sid for q in reqs):
            generer = max(generer, int(reqs[0].get("n") or 1))
            continue
        if all(q.get("m") in ("PUT", "POST", "NOUVELLE")
               and (q.get("url") == base or str(q.get("url") or "").startswith(base + "/"))
               for q in reqs):
            a_jouer.append((txt, reqs))
        else:
            laisses.append(txt)
    if a_jouer:
        TEL_PHOTOS[sid] = ia_photo([sid], [])
    for txt, reqs in a_jouer:
        ok = True
        for q in reqs:
            if q["m"] == "NOUVELLE":
                # Comme l'ecran : la route cree la case, ses reglages
                # suivent sur la liste ENTIERE.
                st, d = interne("POST", q["url"] + "/slots", {"name": q.get("nom")})
                if st < 400 and q.get("champs") and d.get("slots"):
                    neuve = d["slots"][-1]["id"]
                    st, _ = interne("PUT", q["url"], {"slots": [
                        dict(q["champs"], id=x["id"]) if x["id"] == neuve else {"id": x["id"]}
                        for x in d["slots"]]})
            else:
                st, _ = interne(q["m"], q["url"], q.get("body"))
            ok = ok and st < 400
        (faits if ok else laisses).append(txt)
    return {"faits": faits, "laisses": laisses, "generer": generer}


def tel_dire(sid, texte, progres):
    """« Precisions pour le monteur », depuis le telephone. Repurposable :
    la route du Monteur, avec le regard sur la matiere. On the spot : les
    precisions de la serie, relues avec l'exemple (`gabarit_regler`)."""
    c = load_serie(sid)
    if not c:
        raise ValueError("Série introuvable")
    progres("Claude regarde le montage…")
    if prise_slot(c):
        st, r = interne("POST", f"{'/api/series/' + sid}/gabarit", {"notes": texte})
        if st >= 400:
            raise ValueError(r.get("error") or "Erreur")
        if not r.get("job"):
            raise ValueError(r.get("raison") or "Claude n'est pas connecté")
        r = ia_attendre(r["job"])
    else:
        st, r = interne("POST", "/api/ia/parler", {
            "question": texte, "serie_id": sid, "campaign_id": c.get("campaign_id"),
            "regarder": True, "telephone": True})
        if st >= 400:
            raise ValueError(r.get("error") or "Erreur")
    progres("J'applique…")
    out = tel_appliquer_changements(sid, r.get("changements"))
    out.update(reponse=str(r.get("reponse") or "")[:1500], manque=str(r.get("manque") or "")[:600],
               annulable=bool(out["faits"]))
    return out


def tel_gabarit(sid, fichier, lien, progres):
    """La video exemple d'une serie « on the spot », depuis le telephone :
    attachee, lue par Claude, et ses reglages appliques."""
    st, r = interne("POST", f"/api/series/{sid}/gabarit",
                    {"fichier": fichier, "exemple_url": lien})
    if st >= 400:
        raise ValueError(r.get("error") or "Erreur")
    if not r.get("job"):
        return {"faits": [], "laisses": [], "generer": 0, "reponse": "", "manque": "",
                "annulable": False}
    progres("Claude regarde la vidéo…")
    r = ia_attendre(r["job"])
    out = tel_appliquer_changements(sid, r.get("changements"))
    out.update(reponse=str(r.get("reponse") or "")[:1500], manque=str(r.get("manque") or "")[:600],
               annulable=bool(out["faits"]))
    return out


def tel_serie(cid):
    """UNE serie, pour le telephone : quoi filmer, ou en est le montage,
    les videos a recuperer. Champ par champ — ni chemins de dossiers, ni
    reglages, ni rien de la campagne que son nom."""
    c = serie_detail(cid)
    if not c:
        return None
    ia_s = c.get("ia") or {}
    camp = plateau.campaign(c["campaign_id"]) if c.get("campaign_id") else None
    parties, etapes, manque = [], [], []
    for s in c["slots"]:
        if s.get("off") or s.get("incrust"):
            continue
        if s.get("split_role") == "etape":
            etapes.append(str(((s.get("captions") or [""])[0]) or s.get("name") or ""))
            continue
        lie = s.get("path")
        if int(s.get("min", 1) or 0) > 0 and not s.get("usable"):
            manque.append(s["name"])
        parties.append({
            "id": s["id"], "nom": s["name"], "role": s.get("split_role") or "",
            "dur_min": s.get("dur_min") or 0, "dur_max": s.get("dur_max") or 0,
            "complet": 1 if s.get("complet") else 0,
            "consigne": s.get("consigne") or "", "script": s.get("script") or "",
            "textes": [t for t in (s.get("captions") or []) if t],
            "plans": [int(n) for n in (s.get("plans") or [])[:3]
                      if str(n).isdigit()],
            "clips": s.get("usable") or 0,
            # Sans extrait de l'exemple, la partie montre un clip deja
            # filme : c'est la seule reference qu'on ait de ce qu'elle est.
            "apercu": next((x["name"] for x in s.get("clips") or [] if not x["hidden"]), ""),
            "effets": mouvement_dit(remixer.zoom_du_slot(s),
                                    (remixer.transition_du_slot(s) or (None,))[0],
                                    vitesse_slot(s)),
            # Meme regle que le depot du plateau : un dossier lie HORS de
            # `clips/` (Drive, disque externe) ne recoit rien de l'app.
            "depot": 0 if (lie and not (Path(lie).is_dir() and within(CLIPS_DIR, Path(lie)))) else 1})
    j = c.get("job")
    return {"id": c["id"], "nom": c["name"], "campagne": (camp or {}).get("name") or "",
            "campagne_id": (camp or {}).get("id") or 0,
            "mode": "spot" if c.get("prise_slot") else "remix",
            "split": 1 if (c.get("settings") or {}).get("split") else 0,
            "claude": 1 if ia.disponible()[0] else 0,
            "exemple": 1 if ia_s.get("exemple") else 0,
            "exemple_fichier": str(ia_s.get("exemple") or ""),
            "exemple_url": str(ia_s.get("exemple_url") or ""),
            "extraits": 1 if ia_s.get("plans") else 0,
            # Les precisions d'une serie « on the spot » (du texte libre,
            # relu a chaque prise).
            "notes": str(c.get("prise_notes") or ""),
            "annulable": 1 if TEL_PHOTOS.get(c["id"]) else 0,
            "parties": parties, "etapes": etapes, "manque": manque,
            "vrac": len(c.get("vrac") or []),
            "prise_slot": c.get("prise_slot") or "",
            "prises": [{"clip": x["clip"], "attente": 1 if x["attente"] else 0,
                        "video": x["video"], "retire": len(x["retire"])}
                       for x in (c.get("prises_liste") or [])],
            "videos": [{"nom": o["name"], "duree": o["duration"], "taille": o["size"]}
                       for o in c["outputs"][:40]],
            "videos_n": len(c["outputs"]),
            "job": {"id": j["id"]} if j else None}


class HandlerTel(Handler):
    """Le serveur du telephone. Voir le bloc au-dessus : une liste fermee,
    et tout ce qui n'y est pas repond 404."""

    # Un telephone qui se met en veille au milieu d'un envoi laisserait
    # un fil bloque sur la socket et un `.part` sur le disque : au bout de
    # deux minutes sans un octet, la lecture echoue et `recevoir` nettoie.
    timeout = 120

    def log_message(self, fmt, *args):
        try:
            TEL_VUS.append([time.strftime("%H:%M:%S"), self.client_address[0],
                            (fmt % args)[:220]])
        except Exception:                                   # noqa: BLE001
            pass

    def handle(self):
        # UN TELEPHONE QUI TENTE DU HTTPS D'ABORD (Safari le fait pour une
        # adresse scannee ou tapee) envoie un debut de TLS sur un port qui
        # ne parle que http. Sans retour a la ligne dans ces octets, la
        # lecture attendrait 120 s — et le telephone, lui, attend notre
        # reponse avant d'essayer en http : un ecran blanc. On reconnait
        # le premier octet (0x16) et on ferme tout de suite.
        try:
            if self.connection.recv(1, socket.MSG_PEEK) == b"\x16":
                TEL_VUS.append([time.strftime("%H:%M:%S"), self.client_address[0],
                                "essai en https — ferme, le telephone repasse en http"])
                return
        except OSError:
            return
        super().handle()

    def porte(self):
        # Les routes du plateau appellent `porte()` en tete. Heritees ici,
        # elles restent FERMEES sauf pendant un geste de la liste (`_vers`).
        if getattr(self, "_tel_passe", False):
            return True
        self.send_err("Not found", 404)
        return False

    def _seuil(self):
        """Avant meme de regarder le code : la requete vient-elle du
        reseau local, pour NOTRE adresse, de NOTRE page ?"""
        if not telephone.du_reseau_local(self.client_address[0]):
            return False
        hote = (self.headers.get("Host") or "").strip().lower()
        nom, _, port = hote.rpartition(":")
        if port != str(self.server.server_address[1]):
            return False
        # Une adresse IP, un nom « .local » ou localhost — pas un nom de
        # domaine d'Internet qui se ferait passer pour l'ordinateur.
        if not (re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", nom) or nom == "localhost"
                or re.fullmatch(r"[a-z0-9-]{1,63}\.local", nom)):
            return False
        origine = (self.headers.get("Origin") or "").strip().lower()
        if origine and origine != "http://" + hote:
            return False
        return True

    def _jeton(self):
        for bout in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = bout.strip().partition("=")
            if k == telephone.COOKIE:
                return v
        return ""

    def _vers(self, verbe, chemin):
        """Un geste de la liste : la route du plateau qui le fait deja."""
        self.path = chemin
        self._tel_passe = True
        try:
            {"GET": Handler.do_GET, "POST": Handler._post, "PUT": Handler._put}[verbe](self)
        finally:
            self._tel_passe = False

    def _tel(self):
        if not self._seuil():
            return self.send_err("Not found", 404)
        u = urlparse(self.path)
        p, verbe = u.path, self.command
        q = parse_qs(u.query, keep_blank_values=True)

        # --- sans code : la page, et la porte d'entree ---
        if verbe == "GET" and p in ("/", "/index.html"):
            return self.send_file(WEB_DIR / "telephone.html")
        # L'ICONE ET LE MANIFESTE, pour poser la page sur l'ecran d'accueil du
        # telephone comme une app (« Sur l'ecran d'accueil » dans Safari).
        # Sans code : le telephone les demande avant meme qu'on soit entre,
        # et ce sont deux fichiers livres avec l'app, les memes pour tous.
        # iOS va chercher `apple-touch-icon*.png` a la racine de lui-meme.
        if verbe == "GET" and p in ("/icone-180.png", "/apple-touch-icon.png",
                                    "/apple-touch-icon-precomposed.png", "/favicon.ico"):
            return self.send_file(WEB_DIR / "icone-tel-180.png")
        if verbe == "GET" and p == "/icone-512.png":
            return self.send_file(WEB_DIR / "icone-tel-512.png")
        if verbe == "GET" and p == "/manifest.webmanifest":
            corps = json.dumps({
                "name": "Le plateau", "short_name": "Le plateau", "start_url": "/",
                "scope": "/", "display": "standalone",
                "background_color": "#efe9fc", "theme_color": "#f1ecfd",
                "icons": [{"src": "/icone-180.png", "sizes": "180x180", "type": "image/png"},
                          {"src": "/icone-512.png", "sizes": "512x512", "type": "image/png"}],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/manifest+json")
            self.send_header("Content-Length", str(len(corps)))
            self.end_headers()
            self.wfile.write(corps)
            return
        if verbe == "GET" and p == "/t/moi":
            return self.send_json({"ok": telephone.connu(self._jeton())})
        if verbe == "POST" and p == "/t/diag":
            # Sans code (la panne peut etre AVANT l'entree) : 400 caracteres
            # au plus, gardes en memoire, jamais executes ni affiches.
            n = int(self.headers.get("Content-Length") or 0)
            if n > 4000:                # `vider_corps` jettera le reste
                return self.send_err("Trop long", 413)
            self._corps_lu = True
            txt = self.rfile.read(n).decode("utf-8", "replace")[:400] if n > 0 else ""
            TEL_VUS.append([time.strftime("%H:%M:%S"), self.client_address[0],
                            "PAGE : " + " ".join(txt.split())])
            return self.send_json({"ok": True})
        if verbe == "POST" and p == "/t/entrer":
            d = self.body_json()
            jeton, err = telephone.entrer(d.get("code"), self.headers.get("User-Agent") or "")
            if not jeton:
                return self.send_err(err, 403)
            corps = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(corps)))
            self.send_header("Cache-Control", "no-store")
            # HttpOnly : la page ne peut pas lire son propre jeton.
            # SameSite=Strict : aucun autre site ne le fait voyager.
            self.send_header("Set-Cookie", f"{telephone.COOKIE}={jeton}; Max-Age=31536000; "
                                           "Path=/; HttpOnly; SameSite=Strict")
            self.end_headers()
            self.wfile.write(corps)
            return

        # --- tout le reste : avec le jeton ---
        if not telephone.connu(self._jeton()):
            return self.send_err("Code d'entrée demandé", 401)

        if verbe == "POST" and p == "/t/sortir":
            telephone.sortir(self._jeton())
            return self.send_json({"ok": True})

        if verbe == "GET":
            if p == "/t/series":
                return self.send_json({"series": tel_series(), "campagnes": tel_campagnes(),
                                       "claude": 1 if ia.disponible()[0] else 0})
            m = re.fullmatch(r"/t/serie/" + TEL_ID, p)
            if m:
                c = tel_serie(m.group(1))
                return self.send_json(c) if c else self.send_err("Série introuvable", 404)
            m = re.fullmatch(r"/t/job/([a-f0-9]{1,32})", p)
            if m:
                return self._vers("GET", "/api/jobs/" + m.group(1))
            m = re.fullmatch(r"/t/tri/([a-f0-9]{1,32})", p)
            if m:
                return self._vers("GET", "/api/ia/jobs/" + m.group(1))
            # Les noms restent ENCODES tels que le telephone les envoie :
            # la route du plateau les decode et les verifie elle-meme
            # (`safe_filename`, `within`).
            m = re.fullmatch(r"/t/video/" + TEL_ID + r"/([^/]+)", p)
            if m:
                return self._vers("GET", f"/media/{m.group(1)}/output/{m.group(2)}"
                                         + ("?dl=1" if "dl" in q else ""))
            m = re.fullmatch(r"/t/vignette/" + TEL_ID + r"/([^/]+)", p)
            if m:
                return self._vers("GET", f"/media/{m.group(1)}/thumb/{m.group(2)}")
            m = re.fullmatch(r"/t/extrait/" + TEL_ID
                             + r"/(plan-\d{1,3}\.(?:jpg|mp4)|exemple\.[a-z0-9]{2,4})", p)
            if m:
                return self._vers("GET", f"/media/exemple/{m.group(1)}/{m.group(2)}")

        # Fonctionnalité ajoutée : « À valider » sur le téléphone. Deux gestes
        # seulement : lister ce qui attend, dire oui ou non. Rien d'autre
        # de la publication ne passe par ici (ni clé, ni réglage).
        if verbe == "GET" and p == "/t/validations":
            return self.send_json({"liste": [
                {"id": e["id"], "cid": e["cid"], "name": e["name"], "serie": e.get("serie", ""),
                 "campagne": e.get("campagne", ""), "legende": str(e["params"].get("caption") or "")[:300],
                 "doublon": e.get("doublon")} for e in outils.en_attente()]})
        mv = re.fullmatch(r"/t/validation/([a-f0-9]{10})/(oui|non)", p)
        if verbe == "POST" and mv:
            r = outils.decider(mv.group(1), mv.group(2) == "oui")
            return self.send_json(r, 200 if r.get("ok") else 400)

        nom = quote((q.get("name") or [""])[0], safe="")
        if verbe == "POST":
            # --- CREER (23/11) : une campagne, une serie. Le telephone
            # donne un NOM, et pour une serie sa campagne et son mode ;
            # tout le reste est ecrit ici. ---
            # Une question sur la campagne : la reponse vient du brief, du
            # contrat et de la fiche (`camp_question`) — jamais des
            # identifiants des comptes, qui n'y sont pas.
            m = re.fullmatch(r"/t/campagne/(\d{1,9})/question", p)
            if m:
                d = self.body_json()
                q_ = str(d.get("question") or "").strip()[:2000]
                if not q_:
                    return self.send_err("Pose ta question", 400)
                if not ia.disponible()[0]:
                    return self.send_err("Claude n'est pas connecté sur l'ordinateur", 503)
                hist = [(str(x.get("qui") or ""), str(x.get("texte") or "")[:1200])
                        for x in (d.get("historique") or [])[-6:] if isinstance(x, dict)]
                try:
                    return self.send_json(camp_question(m.group(1), q_, hist))
                except ValueError as e:
                    return self.send_err(str(e), 404)
                except ia.IAError as e:
                    return self.send_err(str(e), 502)
            if p == "/t/campagne":
                d = self.body_json()
                st, r = interne("POST", "/api/campaigns",
                                {"name": str(d.get("nom") or "").strip()[:80]})
                return self.send_json(r, st)
            if p == "/t/serie":
                d = self.body_json()
                spot = d.get("mode") == "spot"
                st, r = interne("POST", "/api/series", {
                    "name": str(d.get("nom") or "").strip()[:80],
                    "campaign_id": d.get("campagne") if str(d.get("campagne") or "").isdigit() else "",
                    "slots": ["Prise"] if spot else ["Partie 1"]})
                if st < 400 and spot:
                    interne("PUT", f"/api/series/{r['id']}", {"prise": True})
                return self.send_json({"id": r.get("id")} if st < 400 else r, st)
            # --- LA VIDEO EXEMPLE et la campagne « avec l'IA ». Les corps
            # sont RELUS ici cle par cle avant d'aller au plateau : pas de
            # contrat, et un lien de brief qui mene bien sur Internet. ---
            if p == "/t/exemple":
                return self._vers("POST", f"/api/ia/exemple?name={nom}")
            if p == "/t/exemple/lien":
                st, r = interne("POST", "/api/ia/exemple/lien",
                                {"url": str(self.body_json().get("url") or "")[:500]})
                return self.send_json(r, st)
            if p in ("/t/campagne/ia", "/t/campagne/creer"):
                d = self.body_json()
                bu = str(d.get("brief_url") or "").strip()[:500]
                if bu and not url_publique(bu):
                    return self.send_err("Ce lien ne se lit pas d'ici — colle le texte du brief", 400)
                corps = {"brief": str(d.get("brief") or "")[:200000], "brief_url": bu,
                         "fichier": str(d.get("fichier") or "")[:200]}
                if p == "/t/campagne/ia":
                    st, r = interne("POST", "/api/ia/proposer", corps)
                else:
                    corps.update(proposition=d.get("proposition") if isinstance(d.get("proposition"), dict) else {},
                                 exemple_url=str(d.get("exemple_url") or "")[:500])
                    st, r = interne("POST", "/api/ia/creer", corps)
                return self.send_json(r, st)
            m = re.fullmatch(r"/t/serie/" + TEL_ID + r"/exemple(/appliquer)?", p)
            if m:
                d = self.body_json()
                corps = {"fichier": str(d.get("fichier") or "")[:200]}
                if m.group(2):
                    corps.update(proposition=d.get("proposition") if isinstance(d.get("proposition"), dict) else {},
                                 exemple_url=str(d.get("exemple_url") or "")[:500])
                st, r = interne("POST", f"/api/series/{m.group(1)}/exemple{m.group(2) or ''}", corps)
                return self.send_json({"ok": True} if (m.group(2) and st < 400) else r, st)
            m = re.fullmatch(r"/t/serie/" + TEL_ID + r"/(gabarit|dire|annuler)", p)
            if m:
                sid, quoi = m.group(1), m.group(2)
                if not serie_path(sid):
                    return self.send_err("Série introuvable", 404)
                d = self.body_json()
                if quoi == "annuler":
                    ph = TEL_PHOTOS.pop(sid, "")
                    if not ph or not ia_annuler(ph):
                        return self.send_err("Plus rien à annuler", 404)
                    return self.send_json({"ok": True})
                if not ia.disponible()[0]:
                    return self.send_err("Claude n'est pas connecté sur l'ordinateur", 503)
                if quoi == "gabarit":
                    fichier, lien = str(d.get("fichier") or "")[:200], str(d.get("exemple_url") or "")[:500]
                    return self.send_json({"job": ia_lancer(
                        lambda pr: tel_gabarit(sid, fichier, lien, pr))}, 202)
                texte = str(d.get("texte") or "").strip()[:2000]
                if not texte and not prise_slot(load_serie(sid) or {}):
                    return self.send_err("Écris ce que le monteur doit savoir", 400)
                return self.send_json({"job": ia_lancer(lambda pr: tel_dire(sid, texte, pr))}, 202)
            m = re.fullmatch(r"/t/serie/" + TEL_ID + r"/vrac", p)
            if m:
                return self._vers("POST", f"/api/series/{m.group(1)}/vrac?name={nom}")
            m = re.fullmatch(r"/t/serie/" + TEL_ID + r"/(trier|monter)", p)
            if m:
                return self._vers("POST", f"/api/series/{m.group(1)}/"
                                          + ("trier" if m.group(2) == "trier" else "generate"))
        if verbe == "PUT":
            m = re.fullmatch(r"/t/serie/" + TEL_ID + r"/clip", p)
            sid = (q.get("slot") or [""])[0]
            if m and SAFE_ID.match(sid):
                # `kind=clip` est ECRIT ici : le telephone ne choisit pas
                # (la meme route sait aussi deposer musiques et voix off).
                return self._vers("PUT", f"/api/series/{m.group(1)}/upload"
                                         f"?kind=clip&slot={sid}&name={nom}")
        return self.send_err("Not found", 404)

    def do_GET(self):
        self._tel()

    def _avec_corps(self):
        self._corps_lu = False
        try:
            self._tel()
        finally:
            self.vider_corps()

    do_POST = do_PUT = do_DELETE = _avec_corps


def outils_sorties():
    """Toutes les vidéos montées, avec leur série et leur compte (pour outils.py)."""
    camps = {}
    for st in ("", "onbo"):
        for c in plateau.campaigns(st):
            camps[c["id"]] = c
    out = []
    for s in list_series():
        base = serie_path(s["id"])
        cs = load_serie(s["id"]) or {}
        if not base:
            continue
        od = Path(remixer.output_dir(base, cs))
        cam = camps.get(s.get("campaign_id")) or {}
        try:
            fichiers = sorted(od.glob("*.mp4"))
        except OSError:
            continue
        for f in fichiers:
            out.append({"cid": s["id"], "serie": s["name"], "name": f.name, "path": str(f),
                        "campagne_id": cam.get("id") or 0, "campagne": cam.get("name") or ""})
    return out


outils.HOOKS.update(
    publier=lambda cid, name, **kw: _publier_reel(cid, name, **kw),
    sorties=outils_sorties,
    sortie=lambda cid, name: find_output(cid, name),
    start_job=lambda cid, count: start_job(cid, count),
    series=lambda: [{"id": s["id"], "nom": s["nom"], "campagne": s["campagne"]} for s in tel_series()],
)


def deja_lance(port):
    """Le plateau tourne-t-il DEJA sur ce port ?

    Sans ce test, un deuxieme lancement (double-clic de trop sur
    Lancer.command) trouvait le port occupe, demarrait discretement sur
    8766 et ouvrait une DEUXIEME app, avec sa propre base ouverte deux
    fois. On preferait ouvrir l'existante."""
    import urllib.request                               # noqa: PLC0415
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/fonds",
                                    timeout=1.5) as r:
            return r.status == 200
    except Exception:                                   # noqa: BLE001
        return False


def free_port(start, hote="127.0.0.1"):
    """Premier port libre a partir de `start`.

    SO_REUSEADDR est indispensable ici: sans lui, un port encore en TIME_WAIT
    (juste apres un arret du serveur) parait occupe alors que le serveur
    saurait s'y attacher — et l'app changerait d'adresse a chaque relance.
    """
    for port in range(start, start + 20):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((hote, port))
                return port
            except OSError:
                continue
    return start


def main():
    # La console Windows n'est pas en UTF-8 par defaut: le message de
    # demarrage contient « Séries », « Vidéos »... et plantait si la sortie
    # etait redirigee vers un fichier.
    for flux in (sys.stdout, sys.stderr):
        try:
            flux.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    ok, drawtext, msg = remixer.tools_available()
    SERIES_DIR.mkdir(exist_ok=True)
    plateau.init()          # cree plateau.db et ses colonnes si besoin
    try:
        plateau.reparer_campagnes()       # texte abime sous Windows, une fois
    except Exception:                                   # noqa: BLE001
        pass
    migrer_musiques()
    caught = backfill_outputs()

    if not (WEB_DIR / "index.html").exists():
        sys.exit(f"ERREUR: {WEB_DIR / 'index.html'} est introuvable.")

    if deja_lance(PORT):
        url = f"http://127.0.0.1:{PORT}"
        print("=== Le plateau ===")
        print(f"  Il tourne deja sur {url} — j'ouvre cette fenetre-la.")
        print("  (rien de nouveau n'a ete demarre)\n")
        webbrowser.open(url)
        return

    # Envoi quotidien vers Buffer (series avec `auto_jour`). Lance ICI et
    # pas a l'import: les scripts qui importent server.py ne doivent pas
    # se mettre a generer et publier.
    threading.Thread(target=boucle_auto, daemon=True).start()

    port = free_port(PORT)
    url = f"http://127.0.0.1:{port}"

    print("=== Le plateau ===")
    print(f"  Système:  {portable.systeme()}")
    if not ok:
        print(f"  ffmpeg:   MANQUANT — {msg}")
        print("            Sans lui, rien ne peut être monté.")
        print("            macOS   : brew install ffmpeg")
        print("            Windows : winget install ffmpeg")
        print("            Linux   : sudo apt install ffmpeg")
    else:
        print("  ffmpeg:   OK")
    if not drawtext:
        print("  Textes:   DÉSACTIVÉS — installe Pillow pour les activer :")
        print("            python3 -m pip install pillow")
    print(f"  Séries:   {SERIES_DIR}")
    print(f"  Base:     {plateau.DB_FILE.name} "
          f"({len(plateau.campaigns())} campagnes, {len(plateau.videos())} vidéos"
          f"{f', {caught} rattrapée(s)' if caught else ''})")
    print(f"\n  Ouvre {url}")
    print("  (Ctrl+C pour arrêter)\n")

    # Le telephone, s'il etait allume au dernier arret.
    err = tel_appliquer()
    if err:
        print(f"  Téléphone : {err}")
    elif TEL["srv"]:
        print(f"  Téléphone : {tel_etat()['lien'].split('#')[0]}")

    srv = Serveur(("127.0.0.1", port), Handler)
    # PLATEAU_SANS_NAVIGATEUR: l'app installee ouvre elle-meme sa fenetre
    # (et un essai lance en fond ne doit pas ouvrir d'onglet).
    if not os.environ.get("PLATEAU_SANS_NAVIGATEUR"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêté.")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
