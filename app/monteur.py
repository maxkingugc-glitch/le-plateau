"""LE MONTEUR, UN VRAI AGENT (27/11).

« Le but c'est pas de fix au compte-goutte, c'est que le monteur marche
pour faire les choses que je demande comme toi tu le fais. » Le Monteur
d'avant repondait en UN coup, depuis une liste fermee d'actions, sans
jamais voir ce qui sortait ; ce qui n'existait pas partait a un AUTRE
Claude, qui ecrivait du code sans pouvoir ni l'essayer ni l'appliquer a
la serie (le 27/11 : les mots declencheurs de Rip Skit construits, jamais
poses ; des coupes ratees que personne n'avait regardees).

Ici, Claude Code travaille comme le developpeur qui a ecrit le plateau :
il lit l'etat et le code, il regle la serie par les routes de
l'interface (memes gardes), il MONTE UN ESSAI, le REGARDE (des images)
et l'ECOUTE (ce qui est dit, morceau par morceau), corrige, recommence ;
et quand le plateau ne sait pas faire, il ecrit le code — avec les
filets de « Mes fonctionnalites » (photo avant, verification apres,
« Annuler la derniere ») — puis il l'applique et l'essaie dans la meme
seance. L'essai tourne dans un processus neuf a chaque appel : il prend
le code tel qu'il est sur le disque, sans redemarrer le plateau.

Les outils sont un serveur MCP en bibliotheque standard (ce fichier,
`--mcp`), lance par Claude Code. Chaque outil s'execute dans un processus
a part (`--outil`) qui importe le plateau. Murs :
- une seule serie : chaque route visee doit commencer par
  /api/series/<celle-la> ; rien ne publie (Buffer, Instagram) ; ce qui
  decide ou ca part en ligne (`confirmer`) est mis de cote pour la
  personne, qui clique ;
- ni identifiants ni mots de passe : l'etat donne est celui du Monteur,
  et les fichiers de cles sont interdits de lecture ;
- photo de la serie avant le premier changement, sur disque (« Annuler »
  marche meme apres le redemarrage qui suit un changement de code).
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import chemins
from chemins import CODE, DONNEES

DOSSIER = DONNEES / ".monteur"
PHOTOS = DOSSIER / "photos"
ESSAIS = DOSSIER / "essais"
DELAI = 25 * 60                 # une seance entiere, essais compris
DELAI_OUTIL = 15 * 60           # un outil (un essai de montage peut etre long)

# Ce qu'aucune lecture ni ecriture de l'agent ne touche : les cles, les
# mots de passe des comptes (dans la base), les sources de la porte.
SECRETS = ("plateau.db", "publish_config.json", "instagram.json", "telephone.json",
           "acces.txt", "notion.txt", "discord.txt", ".buffer-org.json")


# ------------------------------------------------------------------
# Les consignes de l'agent
# ------------------------------------------------------------------
SYSTEME = """Tu es le MONTEUR du plateau, l'app de montage vidéo UGC de la personne. Elle te parle \
d'UNE série (sa recette de montage) et tu fais ce qu'elle demande, pour de vrai, comme le \
développeur-monteur qui connaît l'app par cœur. Tu n'as pas de limite d'« actions prévues » : si \
le plateau sait le faire, tu le règles ; s'il ne sait pas, tu l'ajoutes au code ; et dans les deux \
cas tu VÉRIFIES sur une vraie vidéo quand la demande touche à ce qu'on voit ou entend.

Tes outils (serveur « plateau ») :
- etat : l'état détaillé de la série (catégories, clips, réglages, textes, éléments repris de \
l'exemple, ce qui oblige à mal faire). Commence par là.
- reglages : applique des actions du Monteur (catégorie, série, texte_video, repris, moments, \
calage, ranger…), traduites en requêtes sur les routes de l'app, avec leurs gardes.
- route : une requête POST/PUT sur une route de CETTE série (/api/series/<id>/…), pour ce que \
les actions ne couvrent pas. Lis server.py pour connaître la route et son corps.
- essai : monte UNE vidéo d'essai avec le code et les réglages actuels (n'écrit ni dans les \
vidéos de la personne ni dans ses prises montées). Série « on the spot » : la prise la plus \
récente, ou celle que tu nommes ; `reecouter` refait le repérage des ratés de cette prise.
- regarder : des images d'une vidéo (l'essai, un clip, la vidéo exemple) aux instants que tu \
choisis — tu VOIS le résultat.
- ecouter : ce qui est dit dans une vidéo, morceau par morceau avec les instants, et les blancs \
qui restent — pour vérifier des coupes, des répétitions, un mot mangé.
- serie_brute : le serie.json de la série, tel quel.
Et Read / Grep / Glob / Edit / Write dans le dossier du code. CLAUDE.md décrit tout le plateau \
(ses règles, ses pièges, pourquoi chaque chose est faite ainsi) : cherche dedans avec Grep, ne le \
lis pas en entier.

Comment tu travailles :
1. Comprends ce qu'elle veut VRAIMENT. Elle écrit vite, en québécois, parfois dictée : déduis \
ce qui est vague d'après l'état et la matière plutôt que de demander. Ne pose une question que si \
deux lectures mènent à des résultats opposés et qu'on ne peut pas trancher.
   À LA LETTRE : ce qu'elle demande en toutes lettres se fait EXACTEMENT, même si la vidéo \
exemple fait autrement. « Aucun sous-titre », « pas de captions » = action serie \
sous_titres_caches true (ça coupe aussi les captions de la frise : plus rien de ce qui est dit ne \
s'écrit). « Pas de musique » = sans_musique true. « Pas de son », « sans son », « muet » = \
sans_son true : la vidéo sort sans aucune piste son, sa voix comprise — dis-le, et qu'elle dise \
« juste pas de musique » si elle voulait garder sa voix. « Pas d'images » = images_auto false. \
Ces choix sont GARDÉS pour toutes les vidéos, même quand l'exemple change (« CHOIX DE LA \
PERSONNE » dans l'état) : rien d'automatique ne les défait. Vérifie-les sur un essai (regarder : \
aucun texte qui suit la voix ; ecouter : plus de son).
2. Si c'est un réglage qui existe (une combinaison compte), applique-le.
3. Si le plateau ne sait pas le faire, AJOUTE-LE au code : Python 3.9 bibliothèque standard \
seulement, aucune installation ; l'interface est toute dans web/index.html ; un réglage nouveau \
ne change RIEN aux autres séries par défaut ; rends-le demandable au Monteur (SCHEMA_PARLER dans \
ia.py, ia_traduire dans server.py, ia.POUVOIRS) ; un commentaire en français « Fonctionnalité \
ajoutée : … » au-dessus. Puis applique-le à la série.
4. VÉRIFIE dès que la demande touche au résultat (coupes, ce qui apparaît à l'écran, quand, où, \
le son) ou que tu as écrit du code : essai, puis regarder / ecouter. Si ce n'est pas ce qu'elle \
veut, corrige et refais l'essai. Pour un simple texte ou un chiffre, l'essai n'est pas obligatoire.
5. Ne lui demande JAMAIS de faire elle-même ce que tu peux faire, et ne dis jamais « je n'ai pas \
le droit de toucher à la série » : tu l'as, par tes outils.

Murs : tu ne touches qu'à CETTE série. Tu ne publies rien (Buffer, Instagram) ; un changement qui \
décide où ça part en ligne est mis de côté pour qu'elle clique — dis-le. Tu ne lis ni ne demandes \
jamais une clé, un mot de passe ou un identifiant. Tu ne modifies pas les fichiers de données \
(series/, clips/, output/) directement : seulement par tes outils.

Ta réponse finale (elle s'affiche dans la conversation) : en français simple, tutoiement, 2 à 6 \
phrases, sans Markdown ni listes à tirets. Ce que tu as fait, ce que tu as vérifié et comment \
(« j'ai monté un essai : le logo sort sur Ember à 3 s »), et ce qui reste s'il reste quelque \
chose. Pas de jargon de code."""


# ------------------------------------------------------------------
# Les outils, decrits pour Claude Code
# ------------------------------------------------------------------
def _outils():
    try:
        import ia
        item = ia.SCHEMA_PARLER["properties"]["actions"]["items"]
    except Exception:                                           # noqa: BLE001
        item = {"type": "object"}
    rien = {"type": "object", "properties": {}}
    return [
        {"name": "etat", "description": "L'état détaillé de la série (à lire en premier).",
         "inputSchema": rien},
        {"name": "serie_brute", "description": "Le serie.json de la série, tel quel.",
         "inputSchema": rien},
        {"name": "reglages", "description": "Applique des actions du Monteur à la série. "
                                            "Rend ce qui a été fait, refusé ou mis de côté.",
         "inputSchema": {"type": "object", "required": ["actions"],
                         "properties": {"actions": {"type": "array", "items": item}}}},
        {"name": "route", "description": "Une requête POST ou PUT sur une route de CETTE série "
                                         "(/api/series/<id>…). Rend le statut et la réponse.",
         "inputSchema": {"type": "object", "required": ["methode", "chemin", "quoi"],
                         "properties": {"methode": {"type": "string", "enum": ["POST", "PUT"]},
                                        "chemin": {"type": "string"},
                                        "corps": {"type": "object"},
                                        "quoi": {"type": "string", "description":
                                                 "Ce que ça change, en une courte phrase pour la personne, "
                                                 "avant → après (« Sous-titres : taille 119 → 100 »)."}}}},
        {"name": "essai", "description": "Monte UNE vidéo d'essai (code et réglages actuels). "
                                         "Rend son chemin, sa durée et, pour une prise, ce qui a été retiré.",
         "inputSchema": {"type": "object", "properties": {
             "clip": {"type": "string", "description": "Nom de la prise (on the spot), sinon la plus récente."},
             "reecouter": {"type": "boolean", "description": "Refaire le repérage des ratés de cette prise."}}}},
        {"name": "rates", "description": "Série « on the spot » : corrige les passages RATÉS d'une "
                                         "prise (faux départ, phrase recommencée, bégaiement, blanc), en "
                                         "secondes de la PRISE (le fichier déposé, pas la vidéo montée). "
                                         "`retirer` = à couper en plus ; `garder` = coupé à tort, à remettre.",
         "inputSchema": {"type": "object", "properties": {
             "clip": {"type": "string", "description": "Nom de la prise (par défaut celle qu'on contrôle)."},
             "retirer": {"type": "array", "items": {"type": "object", "required": ["debut", "fin"],
                         "properties": {"debut": {"type": "number"}, "fin": {"type": "number"},
                                        "texte": {"type": "string"}}}},
             "garder": {"type": "array", "items": {"type": "object", "required": ["debut", "fin"],
                        "properties": {"debut": {"type": "number"}, "fin": {"type": "number"}}}}}}},
        {"name": "regarder", "description": "Des images d'une vidéo, aux instants donnés (secondes) "
                                            "ou réparties sur toute la durée (n).",
         "inputSchema": {"type": "object", "required": ["video"], "properties": {
             "video": {"type": "string"},
             "instants": {"type": "array", "items": {"type": "number"}},
             "n": {"type": "integer"}}}},
        {"name": "ecouter", "description": "Ce qui est dit dans une vidéo, morceau par morceau, "
                                           "avec les instants, et les blancs qui restent.",
         "inputSchema": {"type": "object", "required": ["video"], "properties": {
             "video": {"type": "string"}}}},
    ]


# ------------------------------------------------------------------
# Le serveur MCP (lance par Claude Code) : JSON-RPC ligne par ligne
# ------------------------------------------------------------------
def _mcp():
    def ecrire(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for ligne in sys.stdin:
        try:
            msg = json.loads(ligne)
        except ValueError:
            continue
        mid, meth = msg.get("id"), msg.get("method")
        if mid is None:
            continue                                   # une notification
        if meth == "initialize":
            v = (msg.get("params") or {}).get("protocolVersion") or "2024-11-05"
            ecrire({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": v, "capabilities": {"tools": {}},
                "serverInfo": {"name": "plateau", "version": "1"}}})
        elif meth == "tools/list":
            ecrire({"jsonrpc": "2.0", "id": mid, "result": {"tools": _outils()}})
        elif meth == "tools/call":
            p = msg.get("params") or {}
            ecrire({"jsonrpc": "2.0", "id": mid,
                    "result": _appeler(str(p.get("name") or ""), p.get("arguments") or {})})
        elif meth == "ping":
            ecrire({"jsonrpc": "2.0", "id": mid, "result": {}})
        else:
            ecrire({"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32601, "message": "méthode inconnue"}})


def _appeler(nom, args):
    """Un outil, dans un processus NEUF : il importe le code tel qu'il est
    sur le disque maintenant (l'agent a pu le modifier)."""
    try:
        r = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--outil", nom],
                           input=json.dumps(args), capture_output=True, text=True,
                           timeout=DELAI_OUTIL, cwd=str(CODE))
        d = json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else None
        if not d:
            raise RuntimeError((r.stderr or "l'outil n'a rien rendu").strip()[-1500:])
    except subprocess.TimeoutExpired:
        d = {"texte": "L'outil a pris trop de temps.", "erreur": True}
    except Exception as e:                                      # noqa: BLE001
        d = {"texte": f"Erreur de l'outil : {e}", "erreur": True}
    contenu = []
    for legende, b64 in d.get("images") or []:
        contenu.append({"type": "text", "text": legende})
        contenu.append({"type": "image", "data": b64, "mimeType": "image/jpeg"})
    contenu.append({"type": "text", "text": str(d.get("texte") or "")[:60000]})
    return {"content": contenu, "isError": bool(d.get("erreur"))}


# ------------------------------------------------------------------
# Les outils eux-memes (processus `--outil`)
# ------------------------------------------------------------------
SID = os.environ.get("MONTEUR_SERIE", "")
# Le controle d'une prise regle TOUT SEUL : il ne defait jamais un choix de
# la personne (server.VERROUS).
AUTO = bool(os.environ.get("MONTEUR_AUTO"))
JOURNAL = os.environ.get("MONTEUR_JOURNAL", "")


def _journal(maj=None):
    try:
        j = json.loads(Path(JOURNAL).read_text("utf-8"))
    except (OSError, ValueError):
        j = {}
    if maj:
        maj(j)
        Path(JOURNAL).write_text(json.dumps(j, ensure_ascii=False), "utf-8")
    return j


def _photo(server):
    """La serie telle qu'elle etait AVANT le premier changement de la
    seance, sur disque : « Annuler » la remet (server.ia_annuler)."""
    if _journal().get("photo"):
        return
    p = server.serie_path(SID)
    pid = uuid.uuid4().hex[:12]
    PHOTOS.mkdir(parents=True, exist_ok=True)
    (PHOTOS / f"{pid}.json").write_text(json.dumps({
        "series": {SID: (p / "serie.json").read_text(encoding="utf-8")}, "campagnes": {}},
        ensure_ascii=False), "utf-8")
    _journal(lambda j: j.update(photo=pid))


def _a_nous(url):
    """La route vise-t-elle CETTE serie, sans rien publier ?"""
    u = str(url or "").split("?")[0]
    base = f"/api/series/{SID}"
    if not (u == base or u.startswith(base + "/")) or ".." in u:
        return False
    return not re.search(r"instagram|publi|buffer|/supprimer|/dupliquer", u, re.I)


def _jouer(server, r):
    m, url = r.get("m"), r.get("url") or ""
    if m == "GENERER":
        _journal(lambda j: j.setdefault("generer", []).append({"serie": r.get("serie"), "n": r.get("n")}))
        return "export demandé (lancé à l'écran)"
    if not _a_nous(url):
        raise PermissionError(f"route hors de la série : {url}")
    if m == "NOUVELLE":
        st, d = server.interne("POST", url + "/slots", {"name": r.get("nom")}, auto=AUTO)
        if st >= 400:
            raise ValueError(d.get("erreur") or f"erreur {st}")
        neuve = d["slots"][-1]
        if r.get("champs"):
            st, d = server.interne("PUT", url, {"slots": [
                dict(r["champs"], id=x["id"]) if x["id"] == neuve["id"] else {"id": x["id"]}
                for x in d["slots"]]}, auto=AUTO)
            if st >= 400:
                raise ValueError(d.get("erreur") or f"erreur {st}")
        return "ok"
    if m not in ("POST", "PUT"):
        raise ValueError(f"méthode {m} refusée")
    st, d = server.interne(m, url, r.get("body") or {}, auto=AUTO)
    if st >= 400:
        raise ValueError(d.get("erreur") or f"erreur {st}")
    return d


def o_etat(server, _a):
    c = server.load_serie(SID)
    if not c:
        return {"texte": "Série introuvable", "erreur": True}
    t = server.ia_contexte_detail(None, SID)
    try:
        obs = server.serie_obstacles(SID, c)
    except Exception:                                           # noqa: BLE001
        obs = []
    if obs:
        t += "\n\nCE QUI OBLIGE À MAL FAIRE :\n" + "\n".join("- " + x for x in obs)
    sl = server.prise_slot(c)
    if sl:
        import remixer
        clips = sorted(remixer.slot_clips_all(server.SERIES_DIR / SID, sl),
                       key=lambda x: os.path.getmtime(x) if os.path.exists(x) else 0)
        t += "\n\nPRISES DÉPOSÉES (la plus récente en dernier ; chemin complet pour ecouter/regarder) :\n" + "\n".join(
            f"- {Path(str(x)).name} : {x}" + (" (montée)" if Path(str(x)).name in (c.get("prises_faites") or {}) else "")
            for x in clips) if clips else "\n\nAucune prise déposée."
    ex = server.exemple_dir(SID)
    vids = sorted(ex.glob("exemple.*")) if ex.is_dir() else []
    if vids:
        t += f"\n\nVIDÉO EXEMPLE : {vids[0]}"
    t += f"\n\nIdentifiant de la série : {SID} (routes : /api/series/{SID}/…)"
    return {"texte": t}


def o_serie_brute(server, _a):
    p = server.serie_path(SID)
    return {"texte": (p / "serie.json").read_text(encoding="utf-8") if p else "Série introuvable"}


def o_reglages(server, a):
    ch = server.ia_traduire(a.get("actions") or [], None, SID, auto=AUTO)
    out = []
    for x in ch:
        if x.get("erreur"):
            out.append("REFUSÉ : " + x["texte"])
            continue
        if x.get("confirmer") or any(r.get("m") not in ("GENERER",) and not _a_nous(r.get("url"))
                                     for r in x.get("requetes") or []):
            _journal(lambda j: j.setdefault("a_confirmer", []).append(x))
            out.append("MIS DE CÔTÉ (la personne doit confirmer d'un clic) : " + x["texte"])
            continue
        _photo(server)
        try:
            for r in x.get("requetes") or []:
                _jouer(server, r)
            _journal(lambda j: j.setdefault("faits", []).append(x["texte"]))
            out.append("FAIT : " + x["texte"])
        except Exception as e:                                  # noqa: BLE001
            out.append(f"ÉCHEC : {x['texte']} — {e}")
    return {"texte": "\n".join(out) or "Aucune action reconnue."}


def o_route(server, a):
    m, url = str(a.get("methode") or "").upper(), str(a.get("chemin") or "")
    if not _a_nous(url):
        return {"texte": "Route refusée : seulement /api/series/" + SID + "/… et rien qui publie.",
                "erreur": True}
    _photo(server)
    try:
        d = _jouer(server, {"m": m, "url": url, "body": a.get("corps") or {}})
    except Exception as e:                                      # noqa: BLE001
        return {"texte": f"Refusé : {e}", "erreur": True}
    # Ce qui s'affiche dans le fil sous « Fait » : une phrase, pas « PUT / ».
    quoi = " ".join(str(a.get("quoi") or "").split())[:200] or "Réglage de la série changé"
    _journal(lambda j: j.setdefault("faits", []).append(quoi))
    t = json.dumps(d, ensure_ascii=False)
    return {"texte": t[:8000]}


def _dans_donnees(chemin):
    try:
        p = Path(str(chemin)).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if p.name in SECRETS or not p.is_file():
        return None
    for base in (DONNEES, CODE):
        try:
            p.relative_to(base)
            return p
        except ValueError:
            pass
    return None


def o_essai(server, a):
    import remixer
    c = server.load_serie(SID)
    if not c:
        return {"texte": "Série introuvable", "erreur": True}
    sortie = ESSAIS / SID
    sortie.mkdir(parents=True, exist_ok=True)
    # On garde les trois derniers essais : l'agent compare souvent avant/apres.
    for vieux in sorted(sortie.glob("*.mp4"), key=os.path.getmtime)[:-3]:
        try:
            vieux.unlink()
        except OSError:
            pass
    info = ""
    sl = server.prise_slot(c)
    c2 = json.loads(json.dumps(c))
    if sl:
        clips = sorted((Path(str(x)) for x in remixer.slot_clips_all(server.SERIES_DIR / SID, sl)),
                       key=lambda x: x.stat().st_mtime if x.exists() else 0)
        if not clips:
            return {"texte": "Aucune prise déposée dans la série : rien à monter.", "erreur": True}
        voulu = str(a.get("clip") or "").strip().lower()
        src = next((x for x in clips if voulu and voulu in x.name.lower()), clips[-1])
        if a.get("reecouter"):
            c = server.load_serie(SID)
            s0 = server.prise_slot(c)
            (s0.get("par_clip") or {}).get(src.name, {}).pop("jete", None)
            server.save_serie(c)
        c = server.prise_ecouter(SID, str(src)) or server.load_serie(SID)
        s2 = server.prise_slot(c)
        jete = ((s2.get("par_clip") or {}).get(src.name) or {}).get("jete") or []
        info = f"Prise : {src.name} ({remixer.probe(str(src))[0] or 0:.1f} s). " + (
            "Passages retirés comme ratés : " + "; ".join(
                f"{x[0]:.2f}–{x[1]:.2f} s « {x[2] if len(x) > 2 else ''} »" for x in jete)
            if jete else "Aucun passage retiré comme raté.")
    if sl:
        # Le meme chemin que le montage reel : la prise imposee, dans SON
        # format (`server.prise_monter_une`).
        out, _fid = server.prise_monter_une(SID, c, src.name, sortie=sortie)
    else:
        c2["output_dir"] = str(sortie)
        out = remixer.generate(server.SERIES_DIR / SID, c2, 1)
    if not out:
        return {"texte": "Le montage n'a rien produit. " + info, "erreur": True}
    v = sortie / Path(str(out[0])).name
    if not v.exists():
        v = Path(str(out[0]))
    d = remixer.probe(str(v))[0] or 0
    _journal(lambda j: j.setdefault("essais", []).append(str(v)))
    return {"texte": f"Essai monté : {v}\nDurée : {d:.2f} s\n{info}"}


def o_regarder(_server, a):
    v = _dans_donnees(a.get("video"))
    if not v:
        return {"texte": "Vidéo introuvable (donne le chemin complet rendu par essai ou etat).",
                "erreur": True}
    import remixer
    duree = remixer.probe(str(v))[0] or 0
    ts = [float(t) for t in (a.get("instants") or []) if isinstance(t, (int, float))][:16]
    if not ts:
        n = max(1, min(16, int(a.get("n") or 8)))
        ts = [round(duree * (k + 0.5) / n, 2) for k in range(n)]
    imgs = []
    with tempfile.TemporaryDirectory() as tmp:
        for k, t in enumerate(ts):
            f = os.path.join(tmp, f"{k}.jpg")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, t):.3f}", "-i", str(v),
                            "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "5", f],
                           capture_output=True)
            if os.path.exists(f):
                imgs.append((f"{t:.2f} s", base64.b64encode(Path(f).read_bytes()).decode()))
    return {"texte": f"{len(imgs)} images de {v.name} (durée {duree:.2f} s).", "images": imgs}


def o_ecouter(_server, a):
    v = _dans_donnees(a.get("video"))
    if not v:
        return {"texte": "Vidéo introuvable.", "erreur": True}
    import transcription
    mots = transcription.mots(str(v), precis=True)
    el = transcription.elans(str(v)) or []
    if not mots:
        return {"texte": "Rien n'est dit (ou pas de sous-titres possibles sur cette machine)."}
    morceaux = []
    for x, y in el:
        if morceaux and x - morceaux[-1][1] < 0.3:
            morceaux[-1][1] = y
        else:
            morceaux.append([x, y])
    lignes = []
    for x, y in morceaux:
        ws = [w for w, t, _f in mots if x - 0.3 <= t < y + 0.05]
        lignes.append(f"{x:6.2f}–{y:6.2f} s : {' '.join(ws) if ws else '(voix sans mot reconnu)'}")
    blancs = [f"{morceaux[k][1]:.2f} s ({morceaux[k + 1][0] - morceaux[k][1]:.2f} s)"
              for k in range(len(morceaux) - 1) if morceaux[k + 1][0] - morceaux[k][1] > 0.35]
    return {"texte": "\n".join(lignes) + ("\n\nBLANCS de plus de 0,35 s : " + ", ".join(blancs)
                                          if blancs else "\n\nAucun blanc de plus de 0,35 s.")}


def o_rates(server, a):
    """Les passages rates d'une prise, corriges (en secondes de la PRISE)."""
    c = server.load_serie(SID)
    sl = server.prise_slot(c) if c else None
    if not sl:
        return {"texte": "Cette série n'a pas de prise.", "erreur": True}
    clip = str(a.get("clip") or os.environ.get("MONTEUR_PRISE") or "").strip()
    if not clip:
        return {"texte": "Donne le nom de la prise.", "erreur": True}
    aj = [(x.get("debut"), x.get("fin"), x.get("texte") or "") for x in a.get("retirer") or []
          if isinstance(x, dict)]
    gd = [(x.get("debut"), x.get("fin")) for x in a.get("garder") or [] if isinstance(x, dict)]
    if not aj and not gd:
        return {"texte": "Rien à changer.", "erreur": True}
    _photo(server)
    try:
        jete = server.prise_rates(SID, clip, aj, gd)
    except Exception as e:                                      # noqa: BLE001
        return {"texte": f"Refusé : {e}", "erreur": True}
    nb = lambda x: f"{float(x):.1f}".replace(".", ",")           # noqa: E731
    for d, f, t in aj:
        _journal(lambda j, d=d, f=f, t=t: j.setdefault("faits", []).append(
            f"Coupé en plus : « {t} »" if t else f"Coupé en plus : {nb(d)}–{nb(f)} s de la prise"))
    for d, f in gd:
        _journal(lambda j, d=d, f=f: j.setdefault("faits", []).append(
            f"Gardé finalement : {nb(d)}–{nb(f)} s de la prise"))
    return {"texte": "Passages retirés maintenant (secondes de la prise) :\n" + "\n".join(
        f"{x[0]:.2f}–{x[1]:.2f} « {x[2] if len(x) > 2 else ''} »" for x in jete)}


OUTILS = {"rates": o_rates, "etat": o_etat, "serie_brute": o_serie_brute, "reglages": o_reglages, "route": o_route,
          "essai": o_essai, "regarder": o_regarder, "ecouter": o_ecouter}


def _outil(nom):
    # Ce qu'imprime le plateau en travaillant (ffmpeg, avertissements) ne
    # doit pas se meler a la reponse : seule la derniere ligne compte.
    vrai = sys.stdout
    sys.stdout = sys.stderr
    try:
        a = json.loads(sys.stdin.read() or "{}")
        if not SID or nom not in OUTILS:
            d = {"texte": "Outil inconnu", "erreur": True}
        else:
            import server
            d = OUTILS[nom](server, a)
    except Exception as e:                                      # noqa: BLE001
        d = {"texte": f"Erreur : {type(e).__name__}: {e}", "erreur": True}
    sys.stdout = vrai
    print(json.dumps(d, ensure_ascii=False))


# ------------------------------------------------------------------
# La seance (appelee par le serveur, dans un fil)
# ------------------------------------------------------------------
_verrou = threading.Lock()

ETIQUETTES = {"etat": "Lit l'état de la série", "serie_brute": "Lit la série",
              "reglages": "Règle la série", "route": "Règle la série",
              "essai": "Monte un essai", "regarder": "Regarde", "ecouter": "Écoute",
              "rates": "Corrige les coupes",
              "Read": "Lit", "Edit": "Modifie", "Write": "Écrit", "Grep": "Cherche dans le code",
              "Glob": "Cherche dans le code"}


def _seance(texte, sid, journal, dit, systeme=None, code=True, prise="", delai=DELAI, auto=False,
            images=()):
    import ia
    b = ia.binaire()
    if not b:
        raise RuntimeError(ia.disponible()[1])
    with tempfile.TemporaryDirectory() as tmp:
        conf = Path(tmp) / "mcp.json"
        env_mcp = {"MONTEUR_SERIE": sid, "MONTEUR_JOURNAL": str(journal), "MONTEUR_PRISE": prise,
                   "MONTEUR_AUTO": "1" if auto else "",
                   "PLATEAU_DONNEES": str(DONNEES), "PATH": os.environ.get("PATH", "")}
        for k in ("HOME", "GGML_BACKEND_PATH", "PYTHONPATH"):
            if os.environ.get(k):
                env_mcp[k] = os.environ[k]
        conf.write_text(json.dumps({"mcpServers": {"plateau": {
            "command": sys.executable, "args": ["-B", str(Path(__file__).resolve()), "--mcp"],
            "env": env_mcp}}}), "utf-8")
        interdits = []
        for f in SECRETS:
            for base in {DONNEES, CODE}:
                chem = "/" + str(base / f).lstrip("/")
                interdits += [f"Read(/{chem})", f"Edit(/{chem})", f"Write(/{chem})"]
        for d in ("series", "clips", "output", "outils", "service-acces"):
            for base in {DONNEES, CODE}:
                chem = "/" + str(base / d).lstrip("/")
                interdits += [f"Edit(/{chem}/**)", f"Write(/{chem}/**)"]
        # `code=False` (le controle d'une prise) : il lit le code s'il en a
        # besoin, il ne l'ecrit pas — on controle une video, on ne construit rien.
        outils = ["Read", "Edit", "Write", "Glob", "Grep"] if code else ["Read", "Glob", "Grep"]
        # Des IMAGES jointes (01/12) : le message part en JSON sur l'entree,
        # les images DEDANS (comme `ia._demander_une`) — Claude les voit
        # d'emblee au lieu de devoir penser a les ouvrir.
        cmd = [b, "-p"] + ([] if images else [texte]) + ["--output-format", "stream-json", "--verbose",
               "--model", ia.SOIGNE, "--system-prompt", systeme or SYSTEME,
               "--permission-mode", "acceptEdits" if code else "default",
               "--tools", ",".join(outils),
               "--allowedTools", *outils, "mcp__plateau",
               "--disallowedTools", *interdits,
               "--mcp-config", str(conf), "--strict-mcp-config",
               "--setting-sources", "", "--no-session-persistence"]
        if images:
            cmd += ["--input-format", "stream-json"]
        env = dict(os.environ, MCP_TOOL_TIMEOUT=str(DELAI_OUTIL * 1000), MCP_TIMEOUT="60000")
        p = subprocess.Popen(cmd, cwd=str(CODE), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.PIPE if images else subprocess.DEVNULL, text=True, env=env)
        if images:
            contenu = []
            for k, f in enumerate(images, 1):
                try:
                    octets = Path(f).read_bytes()
                except OSError:
                    continue
                contenu.append({"type": "text", "text": f"Image jointe {k} ({Path(f).name})"})
                contenu.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": base64.b64encode(octets).decode()}})
            contenu.append({"type": "text", "text": texte})
            p.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": contenu}}) + "\n")
            p.stdin.close()
        minuteur = threading.Timer(delai, p.kill)
        minuteur.start()
        fin = None
        try:
            for ligne in p.stdout:
                try:
                    d = json.loads(ligne)
                except ValueError:
                    continue
                if d.get("type") == "assistant":
                    for c in (d.get("message") or {}).get("content") or []:
                        if c.get("type") == "tool_use":
                            nom = str(c.get("name") or "").replace("mcp__plateau__", "")
                            inp = c.get("input") or {}
                            cible = Path(str(inp.get("file_path") or inp.get("path") or "")).name \
                                if nom in ("Read", "Edit", "Write") else ""
                            dit(f"{ETIQUETTES.get(nom, nom)} {cible}".strip() + "…")
                        elif c.get("type") == "text" and str(c.get("text") or "").strip():
                            # Ce qu'il dit en travaillant (« je monte un essai pour
                            # verifier ») : la premiere phrase suffit au suivi.
                            t = " ".join(str(c["text"]).split())
                            dit(t[:160] + ("…" if len(t) > 160 else ""))
                elif d.get("type") == "result":
                    fin = d
            p.wait()
        finally:
            minuteur.cancel()
    if not fin:
        err = (p.stderr.read() if p.stderr else "").strip()[-400:]
        raise RuntimeError(ia._traduire(err) or "Claude Code s'est arrêté sans répondre")
    if fin.get("is_error"):
        raise RuntimeError(ia._traduire(str(fin.get("result") or "")) or "Erreur de Claude Code")
    return re.sub(r"\*\*|__|^#+\s*", "", str(fin.get("result") or "").strip(), flags=re.M)


def travailler(sid, nom_serie, demande, historique, dit, dicte=False, images=()):
    """Une demande faite au Monteur, de bout en bout. -> {reponse, faits,
    a_confirmer, generer, photo, redemarrer, essais}."""
    import fonctionnalites as F
    import maj
    if not _verrou.acquire(blocking=False):
        raise RuntimeError("Le monteur travaille déjà sur une autre demande — attends qu'il ait fini")
    if not F._verrou.acquire(blocking=False):
        _verrou.release()
        raise RuntimeError("Une construction est en cours — réessaie quand elle a fini")
    nid, avant = uuid.uuid4().hex[:10], None
    DOSSIER.mkdir(parents=True, exist_ok=True)
    journal = DOSSIER / f"seance-{nid}.json"
    journal.write_text("{}", "utf-8")
    try:
        F._photographier(nid)
        avant = F._empreintes()
        fil = "\n".join(f"{'La personne' if q == 'moi' else 'Toi'} : {t}" for q, t in historique[-16:])
        texte = ((f"La conversation jusqu'ici :\n{fil}\n\n" if fil else "")
                 + f"Série : « {nom_serie} » (identifiant {sid}).\n"
                 + ("(Demande DICTÉE puis transcrite : des mots, surtout anglais, peuvent être "
                    "écorchés.)\n" if dicte else "")
                 + f"\nCe qu'elle te demande maintenant :\n{demande}"
                 + (("\n\nELLE A JOINT " + str(len(images)) + " IMAGE(S), au-dessus de ce message. "
                     "Regarde-les d'abord et dis ce que tu y vois : une capture de ce qu'elle veut "
                     "(un style de sous-titres, une place de logo, un montage d'une autre vidéo) se "
                     "refait avec tes outils ; un logo ou une photo à poser dans la vidéo se pose "
                     "s'il existe un moyen de le faire, sinon dis-le clairement. Elles sont aussi sur "
                     "le disque (Read pour les revoir) : " + ", ".join(str(f) for f in images))
                    if images else ""))
        dit("Claude regarde tes images…" if images else "Claude lit la série…")
        rep = _seance(texte, sid, journal, dit, images=images)
        apres = F._empreintes()
        changes = sorted(r for r in set(avant) | set(apres) if avant.get(r) != apres.get(r))
        if changes:
            err = F.verifier(changes)
            if err:
                dit("Une erreur dans le code — Claude la corrige…")
                rep = _seance(texte + "\n\nTu as modifié le code pendant cette demande, mais il ne "
                              "passe pas la vérification :\n" + err + "\nCorrige-le, puis vérifie "
                              "que la série est bien réglée.", sid, journal, dit)
                apres = F._empreintes()
                changes = sorted(r for r in set(avant) | set(apres) if avant.get(r) != apres.get(r))
                err = F.verifier(changes)
                if err:
                    F._remettre(nid)
                    changes = []
                    rep = ("Le code que j'ai écrit ne passait pas la vérification, je l'ai retiré : "
                           "rien n'a changé dans le plateau. " + rep)
        if changes:
            # Enregistre comme une fonctionnalite : « Annuler la derniere » et
            # « Les remettre » apres une mise a jour marchent pareil.
            lst = F.liste() + [{"id": nid, "photo": nid,
                                "demande": f"(Monteur, série « {nom_serie} ») {demande}"[:4000],
                                "reponse": rep[:1500], "fichiers": changes,
                                "version": maj.version(), "date": time.strftime("%Y-%m-%d %H:%M")}]
            F._ecrire(lst)
        else:
            shutil.rmtree(F.PHOTOS / nid, ignore_errors=True)
        j = json.loads(journal.read_text("utf-8") or "{}")
        return {"reponse": rep, "faits": j.get("faits") or [], "a_confirmer": j.get("a_confirmer") or [],
                "generer": j.get("generer") or [], "photo": j.get("photo") or "",
                "essais": j.get("essais") or [], "code": changes,
                "redemarrer": any(r.endswith(".py") for r in changes)}
    except Exception:
        # Une seance qui plante ne laisse pas de code a moitie ecrit.
        try:
            if avant is not None and F._empreintes() != avant:
                F._remettre(nid)
        except Exception:                                       # noqa: BLE001
            pass
        raise
    finally:
        try:
            journal.unlink()
        except OSError:
            pass
        F._verrou.release()
        _verrou.release()


# ------------------------------------------------------------------
# LE CONTROLE D'UNE PRISE (28/11)
# ------------------------------------------------------------------
# « Quand je te donne dans Claude une video exemple, ensuite mon clip, t'es
# capable de refaire a la perfection. Assure-toi que dans l'application ca
# utilise Claude a son plein potentiel. » Ce que je fais dans une
# conversation et que le montage automatique ne faisait pas : REGARDER et
# ECOUTER la video sortie a cote de l'exemple, puis corriger. Apres chaque
# prise montee, une seance de Claude Code fait exactement ca, avec les
# outils du Monteur — sans ecrire de code. Ce qu'il change sur la serie
# (un reglage de sous-titres, un element) vaut pour le format ; ce qu'il
# change dans les coupes (`rates`) ne vaut que pour cette prise. S'il a
# change quelque chose, le plateau remonte la prise (`server.prise_controler`).
DELAI_CONTROLE = 15 * 60

SYSTEME_CONTROLE = """Tu es le MONTEUR du plateau, et tu fais le CONTRÔLE QUALITÉ d'une vidéo \
qui vient d'être montée toute seule : une prise de talking head filmée d'une traite (avec ses \
phrases ratées, ses blancs, ses reprises), montée d'après une VIDÉO EXEMPLE. La personne veut \
que la vidéo soit aussi bien faite que si un monteur humain l'avait coupée à la main en regardant \
l'exemple. Elle préfère que ce soit long mais parfait.

On te donne : ce qui est dit dans la PRISE (morceau par morceau, en secondes de la prise), les \
passages déjà retirés comme ratés, ce qui est dit dans la VIDÉO MONTÉE, ce qui est dit dans \
l'EXEMPLE, et les éléments repris de l'exemple. Tu as les outils du Monteur : regarder, ecouter, \
rates (corrige les coupes de la prise), reglages / route (l'habillage de la série), essai \
(remonte la prise avec tes corrections), etat.

Ce que tu vérifies, dans cet ordre :
1. LES COUPES. Chaque phrase dite UNE seule fois, dans sa DERNIÈRE version complète ; aucun faux \
départ, aucune phrase laissée en plan puis reprise, aucun bégaiement (« I can a withdraw », « it \
boosts it boosts »), aucun « euh » isolé, aucun mot mangé ou coupé au milieu, surtout le dernier \
mot de chaque phrase. Aucun blanc de plus de 0,3 s. Compare la vidéo montée avec la prise : ce qui \
reste de raté se retire avec `rates` → `retirer` (secondes de la PRISE, prends-les dans la \
transcription de la prise, et vérifie avec `ecouter` sur le fichier de la prise si tu doutes) ; un \
vrai bout de phrase retiré à tort se remet avec `garder`. Whisper écrit parfois mal un mot bien \
dit (« Such about R.Y. » pour « such a bad ROI ») : un passage mal transcrit qui n'est PAS suivi \
d'une reprise est une vraie phrase, on ne le retire jamais pour ça.
2. LE FORMAT. Regarde une dizaine d'images de la vidéo montée et de l'exemple aux moments qui se \
répondent : sous-titres dans le style du plateau (police et taille normales, en bas, sans \
majuscules forcées — la personne ne veut PAS ceux de l'exemple) ; les éléments repris arrivent \
sur les bons mots, ne cachent pas le visage, ne débordent pas ; rien de l'auteur de l'exemple qui \
ne soit pas à nous (son code, son pseudo). Ce qui s'écarte de l'exemple et qui se règle \
(reglages, repris), règle-le. Une différence voulue par les consignes de la personne reste, \
et « CE QUE LA PERSONNE A CHOISI » aussi, à la lettre : sans sous-titres, sans musique, sans son, \
sans images — même si l'exemple en a. Vérifie au contraire que la vidéo le RESPECTE (aucun texte \
qui suit la voix, aucune musique, aucune piste son) et dis-le si ce n'est pas le cas.
3. LES IMAGES AUTO (petites images trouvées sur le web et posées toutes seules sur ce qui est dit) : \
regarde chacune à son instant. Une image qui ne montre pas le bon sujet (« Ember » l'app ≠ Ember.js), \
qui tombe à côté du mot, qui cache le visage, qui sort de la zone sûre (le haut de l'écran), qui \
s'affiche en même temps qu'une autre image ou qu'un élément repris, ou qui montre un concurrent du \
client : retire-la avec \
`route` POST /api/series/<id>/images-auto {"clip": <la prise>, "sujet": <son sujet>, "off": true}.
4. Si tu as corrigé quoi que ce soit : `essai`, puis réécoute et regarde l'essai. Deux tours de \
correction au plus. Si tout est bon du premier coup, ne change RIEN et n'appelle pas essai.

Murs : tu n'écris pas de code. Tu ne touches qu'à cette série. Tu ne publies rien. Tu ne changes pas \
ce qui est déjà bien.

Ta réponse finale (elle s'affiche sous la vidéo) : en français simple, tutoiement, 1 à 4 phrases, \
sans Markdown ni listes. Ce que tu as vérifié, ce que tu as corrigé (« j'ai coupé le faux départ \
du début et le "it boosts" en double »), et les mots dont tu doutes s'il y en a."""


def _ecoute(chemin):
    try:
        return o_ecouter(None, {"video": chemin}).get("texte") or ""
    except Exception as e:                                      # noqa: BLE001
        return f"(écoute impossible : {e})"


def controler(sid, nom_serie, clip, prise, video, dit):
    """Le controle de la video montee d'une prise. -> {reponse, faits, photo}.
    Leve RuntimeError si le monteur est deja occupe."""
    import server
    if not _verrou.acquire(blocking=False):
        raise RuntimeError("le monteur était occupé par une autre demande")
    nid = uuid.uuid4().hex[:10]
    DOSSIER.mkdir(parents=True, exist_ok=True)
    journal = DOSSIER / f"controle-{nid}.json"
    journal.write_text("{}", "utf-8")
    try:
        dit("j'écoute la prise et la vidéo montée…")
        c = server.load_serie(sid) or {}
        sl = server.prise_slot(c) or {}
        jete = ((sl.get("par_clip") or {}).get(clip) or {}).get("jete") or []
        ex = server.exemple_dir(sid)
        exs = sorted(ex.glob("exemple.*")) if ex.is_dir() else []
        cq = c.get("calque") or {}
        se = c.get("script_exemple") or {}
        bouts = [f"Série : « {nom_serie} » (identifiant {sid}).",
                 f"PRISE : {clip} — fichier {prise}",
                 f"VIDÉO MONTÉE À CONTRÔLER : {video}",
                 "CE QUI EST DIT DANS LA PRISE (secondes de la prise) :\n" + _ecoute(prise),
                 "PASSAGES DÉJÀ RETIRÉS COMME RATÉS (secondes de la prise) :\n" + ("\n".join(
                     f"{x[0]:.2f}–{x[1]:.2f} « {x[2] if len(x) > 2 else ''} »" for x in jete) or "aucun"),
                 "CE QUI EST DIT DANS LA VIDÉO MONTÉE (secondes de la vidéo) :\n" + _ecoute(video)]
        if exs:
            bouts.append(f"VIDÉO EXEMPLE : {exs[0]}\nCE QUI EST DIT DANS L'EXEMPLE :\n" + _ecoute(str(exs[0])))
        if se.get("adapte"):
            bouts.append("LE SCRIPT PRÉVU (indicatif : la prise peut dire autre chose) :\n" + se["adapte"][:3000])
        els = [e for e in cq.get("elements") or [] if not e.get("off")]
        if els:
            bouts.append("ÉLÉMENTS REPRIS DE L'EXEMPLE (posés par-dessus la personne) :\n" + "\n".join(
                f"- {e.get('nom')} : dans l'exemple de {float(e.get('t0') or 0):.1f} à "
                f"{float(e.get('t1') or 0):.1f} s" + (f", déclenché par « {e['declencheur']} »"
                                                   if e.get("declencheur") else "")
                for e in els))
        try:
            import images_auto
            fi = images_auto.fiche(server.SERIES_DIR / sid, prise) or {}
        except Exception:                                       # noqa: BLE001
            fi = {}
        ims = [x for x in fi.get("images") or [] if not x.get("off")]
        if ims:
            bouts.append("IMAGES AUTO posées sur cette prise (secondes de la PRISE, à retrouver dans la "
                         "vidéo montée par ce qui est dit) :\n" + "\n".join(
                             f"- « {x.get('sujet')} » de {float(x.get('debut') or 0):.1f} à "
                             f"{float(x.get('fin') or 0):.1f} s" for x in ims))
        notes = "\n".join(x for x in ((c.get("prise_notes") or "").strip(),
                                       server.consignes_texte(c, titre=False)) if x)
        if notes:
            bouts.append("CONSIGNES ET RÈGLES DE PRISE DE LA PERSONNE (elles passent avant tout) :\n" + notes)
        choix = server.choix_liste(c)
        if choix:
            bouts.append("CE QUE LA PERSONNE A CHOISI (à la lettre, même si l'exemple fait autrement ; "
                         "n'essaie pas de le changer, le plateau le refuserait) : "
                         + " ; ".join(x["texte"] for x in choix))
        dit("Claude regarde la vidéo…")
        rep = _seance("\n\n".join(bouts) + "\n\nContrôle cette vidéo et corrige ce qui ne va pas.",
                      sid, journal, dit, systeme=SYSTEME_CONTROLE, code=False, prise=clip,
                      delai=DELAI_CONTROLE, auto=True)
        j = json.loads(journal.read_text("utf-8") or "{}")
        return {"reponse": rep, "faits": j.get("faits") or [], "photo": j.get("photo") or ""}
    finally:
        try:
            journal.unlink()
        except OSError:
            pass
        _verrou.release()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--mcp":
        _mcp()
    elif len(sys.argv) >= 3 and sys.argv[1] == "--outil":
        _outil(sys.argv[2])
