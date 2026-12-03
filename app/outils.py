"""Les outils ajoutés (page /outils et page « À valider » du téléphone).

Fonctionnalité ajoutée : validation avant publication, tableau de bord des
revenus, doublons visuels, variantes uniques, commande vocale.

  - validation : `publier()` du serveur demande ici l'accord de la personne
    (téléphone ou page Outils) avant d'envoyer quoi que ce soit à Buffer.
  - revenus (CAD) : l'estimé par jour / par deal (vidéos « Posté » × tarif par vidéo de la
    campagne ; un deal au CPM est « variable », jamais inventé) et le reçu (paiements
    ajoutés à la main, table `paiements`).
  - doublons : empreinte visuelle (dHash, 1 image par seconde) de chaque vidéo
    montée ; deux vidéos d'un même compte qui se ressemblent sont signalées.
  - variantes : copie d'une vidéo avec métadonnées retirées et de très légères
    variations d'encodage. À réserver à tes propres comptes et à ce que les
    règles des plateformes et de tes clients permettent.
  - voix : micro -> whisper local (rien ne part sur Internet) -> « monte 5
    variantes de la série X », confirmé par un bouton avant d'agir.

Le serveur branche ses fonctions dans `HOOKS` (publier, sorties, start_job,
series) : ce module n'importe jamais `server`. Stdlib seulement.
"""
import base64
import difflib
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from pathlib import Path

import chemins
import plateau

DONNEES = chemins.DONNEES
CONF = DONNEES / "outils.json"
VALID = DONNEES / "validations.json"
EMPREINTES = DONNEES / ".empreintes-video.json"
HOOKS = {}                      # rempli par server.py
_VERROU = threading.RLock()
JOBS = {}


# ------------------------------------------------------------------
# Petits utilitaires
# ------------------------------------------------------------------
def _lire(chemin, defaut):
    try:
        return json.loads(Path(chemin).read_text("utf-8"))
    except (OSError, ValueError):
        return defaut


def _ecrire(chemin, obj):
    chemin = Path(chemin)
    tmp = chemin.with_suffix(chemin.suffix + ".part")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, chemin)


def _norm(t):
    t = unicodedata.normalize("NFKD", str(t).lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]+", " ", t).strip()


def reglages():
    c = _lire(CONF, {})
    return {"validation": bool(c.get("validation"))}


def regler(**kw):
    with _VERROU:
        c = _lire(CONF, {})
        if "validation" in kw:
            c["validation"] = bool(kw["validation"])
        _ecrire(CONF, c)
    return reglages()


# ------------------------------------------------------------------
# 4. Validation avant publication
# ------------------------------------------------------------------
_PARAMS_OK = ("channel_id", "caption", "mode", "due_at", "garder", "maintenant")


def validation_requise():
    return reglages()["validation"]


def demander(cid, name, params):
    """Met la publication en attente (une seule fois par vidéo)."""
    params = {k: v for k, v in (params or {}).items()
              if k in _PARAMS_OK and isinstance(v, (str, int, float, bool, type(None)))}
    with _VERROU:
        liste = _lire(VALID, [])
        for e in liste:
            if e["statut"] == "attente" and e["cid"] == cid and e["name"] == name:
                e["params"] = params
                _ecrire(VALID, liste)
                return e
        e = {"id": uuid.uuid4().hex[:10], "cid": cid, "name": name, "params": params,
             "statut": "attente", "cree": time.time(), "message": ""}
        liste.append(e)
        _ecrire(VALID, liste[-300:])
        return e


def en_attente(detail=True):
    out = []
    for e in _lire(VALID, []):
        if e["statut"] != "attente":
            continue
        d = dict(e)
        if detail:
            d.update(_contexte(e["cid"], e["name"]))
        out.append(d)
    return out


def _contexte(cid, name):
    info = {"serie": "", "campagne": "", "doublon": None}
    for s in HOOKS["sorties"]():
        if s["cid"] == cid and s["name"] == name:
            info.update(serie=s["serie"], campagne=s["campagne"])
            info["doublon"] = _plus_proche(s)
            break
    return info


def decider(vid, oui):
    with _VERROU:
        liste = _lire(VALID, [])
        e = next((x for x in liste if x["id"] == vid and x["statut"] == "attente"), None)
        if not e:
            return {"ok": False, "erreur": "Déjà traitée ou introuvable"}
        e["statut"] = "accepte" if oui else "refuse"
        e["decide"] = time.time()
        _ecrire(VALID, liste)
    if not oui:
        return {"ok": True, "statut": "refuse"}
    try:
        HOOKS["publier"](e["cid"], e["name"], **e["params"])
    except Exception as err:                                    # noqa: BLE001
        with _VERROU:
            liste = _lire(VALID, [])
            for x in liste:
                if x["id"] == vid:
                    x["statut"], x["message"] = "erreur", str(err)[:300]
            _ecrire(VALID, liste)
        return {"ok": False, "erreur": str(err)}
    return {"ok": True, "statut": "accepte"}


# ------------------------------------------------------------------
# 5. Revenus (en dollars canadiens)
# ------------------------------------------------------------------
# Deux chiffres qu'on ne mélange pas : l'ESTIMÉ (vidéos « Posté » × tarif par vidéo du deal,
# calculé) et le REÇU (paiements ajoutés à la main, ce qui est vraiment arrivé). Les compter
# ensemble ferait payer deux fois la même vidéo.
DEVISE = "CAD"


def _table():
    con = plateau.db()
    con.execute("CREATE TABLE IF NOT EXISTS paiements ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id INTEGER NOT NULL DEFAULT 0, "
                "day TEXT NOT NULL, amount REAL NOT NULL, note TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL DEFAULT (datetime('now')))")
    con.commit()
    return con


def _campagnes():
    camps = {}
    for st in ("", "onbo"):
        for c in plateau.campaigns(st):
            camps[c["id"]] = c
    return camps


def ajouter_paiement(d):
    try:
        montant = round(float(str(d.get("amount")).replace(",", ".").replace("\u00a0", "").replace(" ", "")), 2)
    except ValueError:
        raise ValueError("Montant invalide")
    if montant == 0 or abs(montant) > 10_000_000:
        raise ValueError("Montant invalide")
    jour = str(d.get("day") or time.strftime("%Y-%m-%d"))[:10]
    try:
        time.strptime(jour, "%Y-%m-%d")
    except ValueError:
        raise ValueError("Date invalide")
    try:
        cid = int(d.get("campaign_id") or 0)
    except (TypeError, ValueError):
        raise ValueError("Deal invalide")
    if cid and cid not in _campagnes():
        raise ValueError("Deal introuvable")
    note = " ".join(str(d.get("note") or "").split())[:200]
    con = _table()
    cur = con.execute("INSERT INTO paiements (campaign_id, day, amount, note) VALUES (?,?,?,?)",
                      (cid, jour, montant, note))
    con.commit()
    return cur.lastrowid


def supprimer_paiement(pid):
    con = _table()
    con.execute("DELETE FROM paiements WHERE id=?", (int(pid),))
    con.commit()


def revenus(jours=90):
    jours = max(7, min(int(jours or 90), 730))
    con = _table()
    camps = _campagnes()
    par_jour_cid = {}                                # (cid, jour) -> posts
    for r in con.execute("SELECT campaign_id cid, substr(publish_date,1,10) d, COUNT(*) n "
                         "FROM videos WHERE status='Posté' AND publish_date!='' "
                         "GROUP BY campaign_id, substr(publish_date,1,10)"):
        par_jour_cid[(r["cid"], r["d"])] = par_jour_cid.get((r["cid"], r["d"]), 0) + r["n"]
    for r in con.execute("SELECT campaign_id cid, day d, n FROM posts_kept"):
        par_jour_cid[(r["cid"], r["d"])] = par_jour_cid.get((r["cid"], r["d"]), 0) + r["n"]
    montees = {r["d"]: r["n"] for r in con.execute(
        "SELECT substr(datetime(at,'unixepoch','localtime'),1,10) d, COUNT(*) n "
        "FROM generations GROUP BY 1")}

    debut = time.strftime("%Y-%m-%d", time.localtime(time.time() - (jours - 1) * 86400))
    jours_liste = [time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
                   for i in range(jours - 1, -1, -1)]
    tab = {j: {"jour": j, "posts": 0, "estime": 0.0, "recu": 0.0, "variable": 0,
               "montees": montees.get(j, 0)} for j in jours_liste}
    deals = {}

    def deal(cid):
        c = camps.get(cid)
        return deals.setdefault(cid, {
            "id": cid, "nom": (c or {}).get("name") or "Sans deal", "posts": 0, "estime": 0.0,
            "recu": 0.0, "variable": 0, "tarif": plateau.per_video_amount(c) if c else 0.0})

    for (cid, d), n in par_jour_cid.items():
        if d < debut or d not in tab:
            continue
        t = deal(cid)
        tarif = t["tarif"]
        tab[d]["posts"] += n
        t["posts"] += n
        if tarif:
            tab[d]["estime"] += n * tarif
            t["estime"] += n * tarif
        else:
            tab[d]["variable"] += n
            t["variable"] += n
    paiements = []
    for r in con.execute("SELECT id, campaign_id cid, day, amount, note FROM paiements "
                         "WHERE day>=? ORDER BY day DESC, id DESC", (debut,)):
        if r["day"] in tab:
            tab[r["day"]]["recu"] += r["amount"]
        deal(r["cid"])["recu"] += r["amount"]
        paiements.append({"id": r["id"], "jour": r["day"], "montant": r["amount"], "note": r["note"],
                          "deal": (camps.get(r["cid"]) or {}).get("name") or "Sans deal",
                          "campagne_id": r["cid"]})
    liste_deals = sorted(deals.values(), key=lambda x: -(x["recu"] or x["estime"]))
    for t in liste_deals:
        t["estime"], t["recu"] = round(t["estime"], 2), round(t["recu"], 2)
    serie = list(tab.values())
    for j in serie:
        j["estime"], j["recu"] = round(j["estime"], 2), round(j["recu"], 2)
    estime = round(sum(j["estime"] for j in serie), 2)
    recu = round(sum(j["recu"] for j in serie), 2)
    posts = sum(j["posts"] for j in serie)
    avec_tarif = sum(j["posts"] - j["variable"] for j in serie)
    mois = time.strftime("%Y-%m")
    return {"devise": DEVISE, "jours": jours, "serie": serie, "deals": liste_deals,
            "paiements": paiements,
            "campagnes": [{"id": c["id"], "nom": c["name"]} for c in camps.values()],
            "estime": estime, "recu": recu, "ecart": round(recu - estime, 2), "posts": posts,
            "par_video": round(estime / avec_tarif, 2) if avec_tarif else 0,
            "mois_recu": round(sum(j["recu"] for j in serie if j["jour"].startswith(mois)), 2),
            "mois_estime": round(sum(j["estime"] for j in serie if j["jour"].startswith(mois)), 2),
            "montees": sum(j["montees"] for j in serie),
            "variable": sum(j["variable"] for j in serie)}


# ------------------------------------------------------------------
# 6. Doublons visuels (dHash)
# ------------------------------------------------------------------
def _hashes(path):
    """Un hash de 64 bits par seconde (60 s max). Mis en cache."""
    p = str(path)
    try:
        st = os.stat(p)
    except OSError:
        return []
    cle = f"{p}|{int(st.st_mtime)}|{st.st_size}"
    with _VERROU:
        cache = _lire(EMPREINTES, {})
        if cle in cache:
            return cache[cle]
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", p, "-t", "60", "-an",
                        "-vf", "fps=1,scale=9:8:flags=area,format=gray",
                        "-f", "rawvideo", "-"], capture_output=True)
    data, hs = r.stdout, []
    for i in range(0, len(data) - 71, 72):
        f, bits = data[i:i + 72], 0
        for rang in range(8):
            ligne = f[rang * 9:rang * 9 + 9]
            for c in range(8):
                bits = (bits << 1) | (1 if ligne[c] > ligne[c + 1] else 0)
        if 8 <= bin(bits).count("1") <= 56:           # une image unie ne prouve rien
            hs.append(bits)
    with _VERROU:
        cache = _lire(EMPREINTES, {})
        cache = {k: v for k, v in cache.items() if os.path.exists(k.split("|")[0])}
        cache[cle] = hs
        _ecrire(EMPREINTES, cache)
    return hs


def _part(x, y):
    if not x or not y:
        return 0.0
    ok = sum(1 for h in x if min(bin(h ^ g).count("1") for g in y) <= 8)
    return ok / len(x)


def similarite(a, b):
    return round(min(_part(a, b), _part(b, a)), 3)


def _plus_proche(s):
    """La vidéo du même compte qui ressemble le plus à `s` (ou None)."""
    mine = _hashes(s["path"])
    meilleur = None
    for o in HOOKS["sorties"]():
        if o["path"] == s["path"] or o["campagne_id"] != s["campagne_id"]:
            continue
        sc = similarite(mine, _hashes(o["path"]))
        if sc >= 0.5 and (not meilleur or sc > meilleur["score"]):
            meilleur = {"name": o["name"], "serie": o["serie"], "score": sc}
    return meilleur


def _job(fn, *a):
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = {"id": jid, "status": "running", "done": 0, "total": 0, "resultat": None,
                 "erreur": ""}

    def marche():
        try:
            JOBS[jid]["resultat"] = fn(JOBS[jid], *a)
            JOBS[jid]["status"] = "done"
        except Exception as e:                                  # noqa: BLE001
            JOBS[jid].update(status="error", erreur=str(e)[:300])
    threading.Thread(target=marche, daemon=True).start()
    return jid


def _scan(job, seuil=0.6):
    sorties = HOOKS["sorties"]()
    job["total"] = len(sorties)
    hs = {}
    for s in sorties:
        hs[s["path"]] = _hashes(s["path"])
        job["done"] += 1
    paires = []
    for i, a in enumerate(sorties):
        for b in sorties[i + 1:]:
            if a["campagne_id"] != b["campagne_id"]:
                continue
            sc = similarite(hs[a["path"]], hs[b["path"]])
            if sc >= seuil:
                paires.append({"a": a["name"], "a_cid": a["cid"], "b": b["name"], "b_cid": b["cid"],
                               "campagne": a["campagne"], "score": sc})
    paires.sort(key=lambda p: -p["score"])
    return {"videos": len(sorties), "paires": paires[:100], "seuil": seuil}


def lancer_scan():
    return _job(_scan)


# ------------------------------------------------------------------
# 7. Variantes uniques
# ------------------------------------------------------------------
def _taille(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
                       capture_output=True, text=True)
    m = re.match(r"(\d+)x(\d+)", r.stdout.strip())
    return (int(m.group(1)), int(m.group(2))) if m else (0, 0)


def _pair(n):
    return max(2, int(n) // 2 * 2)


def _une_variante(src, dst, rnd, a_audio, nettoyer_seulement):
    sortie_commune = ["-map_metadata", "-1", "-map_chapters", "-1", "-fflags", "+bitexact",
                      "-movflags", "+faststart"]
    if nettoyer_seulement:
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-c", "copy", *sortie_commune, str(dst)]
    else:
        w, h = _taille(src)
        if not w:
            raise RuntimeError("Dimensions illisibles")
        cx, cy = rnd.uniform(0.004, 0.012), rnd.uniform(0.004, 0.012)
        w2, h2 = _pair(w * (1 - cx)), _pair(h * (1 - cy))
        x, y = rnd.randint(0, max(0, w - w2)), rnd.randint(0, max(0, h - h2))
        vit = 1 + rnd.uniform(-0.01, 0.01)
        vf = (f"crop={w2}:{h2}:{x}:{y},scale={w}:{h}:flags=bicubic,"
              f"eq=brightness={rnd.uniform(-0.012, 0.012):.4f}:saturation={1 + rnd.uniform(-0.03, 0.03):.4f},"
              f"noise=alls={rnd.randint(1, 3)}:allf=t,setpts=PTS/{vit:.5f}")
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-vf", vf]
        if a_audio:
            cmd += ["-af", f"atempo={vit:.5f}", "-c:a", "aac", "-b:a", f"{rnd.choice([128, 144, 160])}k"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", "libx264", "-crf", str(rnd.randint(18, 21)), "-preset", "medium",
                "-g", str(rnd.choice([48, 60, 72, 90, 120])), "-pix_fmt", "yuv420p",
                "-flags:v", "+bitexact", *sortie_commune, str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not Path(dst).exists():
        raise RuntimeError((r.stderr or "ffmpeg a échoué").strip()[-200:])


def _variantes(job, cid, name, n, mode):
    import remixer
    src = HOOKS["sortie"](cid, name)
    if not src:
        raise RuntimeError("Vidéo introuvable")
    dossier = Path(src).parent
    a_audio = remixer.probe(str(src))[1]
    job["total"] = n
    noms = []
    for _ in range(n):
        rnd = random.SystemRandom()
        suffixe = ("net" if mode == "nettoyer" else "v" + "".join(rnd.choice("0123456789abcdef") for _ in range(4)))
        dst = dossier / f"{Path(name).stem}-{suffixe}.mp4"
        _une_variante(src, dst, rnd, a_audio, mode == "nettoyer")
        noms.append(dst.name)
        job["done"] += 1
        if mode == "nettoyer":
            break
    return {"noms": noms}


def lancer_variantes(cid, name, n, mode="varier"):
    n = max(1, min(int(n or 1), 20))
    return _job(_variantes, cid, name, n, "nettoyer" if mode == "nettoyer" else "varier")


# ------------------------------------------------------------------
# 9. Voix
# ------------------------------------------------------------------
_NOMBRES = {"un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6, "sept": 7,
            "huit": 8, "neuf": 9, "dix": 10, "onze": 11, "douze": 12, "quinze": 15, "vingt": 20,
            "trente": 30, "cinquante": 50}
_VERBES_MONTER = ("monte", "monter", "montez", "genere", "generer", "fais", "faire", "cree", "creer",
                  "lance", "lancer", "produis")


def comprendre(texte, series):
    """Texte dit -> {action, serie_id, serie_nom, count} ou une explication."""
    t = _norm(texte)
    mots = t.split()
    if not mots:
        return {"ok": False, "texte": texte, "message": "Je n'ai rien entendu."}
    if any(m in ("valide", "valider", "accepte", "accepter", "publie", "publier") for m in mots):
        att = en_attente(detail=False)
        if not att:
            return {"ok": False, "texte": texte, "message": "Aucune publication en attente."}
        return {"ok": True, "texte": texte, "action": "valider", "id": att[0]["id"],
                "resume": f"Valider et publier « {att[0]['name']} »"}
    if any(m in ("refuse", "refuser", "annule", "annuler", "rejette") for m in mots):
        att = en_attente(detail=False)
        if not att:
            return {"ok": False, "texte": texte, "message": "Aucune publication en attente."}
        return {"ok": True, "texte": texte, "action": "refuser", "id": att[0]["id"],
                "resume": f"Refuser « {att[0]['name']} »"}
    if not any(m in _VERBES_MONTER for m in mots):
        return {"ok": False, "texte": texte,
                "message": "Dis par exemple : « monte cinq variantes de la série Fitness »."}
    count = 1
    for m in mots:
        if m.isdigit():
            count = int(m)
            break
        if m in _NOMBRES:
            count = _NOMBRES[m]
            break
    count = max(1, min(count, 200))
    meilleur, score = None, 0.0
    for s in series:
        nom = _norm(s["nom"])
        if not nom:
            continue
        n = len(nom.split())
        for taille in {max(1, n - 1), n, n + 1}:
            for i in range(0, max(1, len(mots) - taille + 1)):
                fenetre = " ".join(mots[i:i + taille])
                r = difflib.SequenceMatcher(None, nom, fenetre).ratio()
                if nom in t:
                    r = max(r, 0.99)
                if r > score:
                    meilleur, score = s, r
    if not meilleur or score < 0.72:
        return {"ok": False, "texte": texte,
                "message": "Je n'ai pas reconnu la série. Séries : "
                           + ", ".join(s["nom"] for s in series[:8])}
    return {"ok": True, "texte": texte, "action": "monter", "serie_id": meilleur["id"],
            "serie_nom": meilleur["nom"], "count": count, "confiance": round(score, 2),
            "resume": f"Monter {count} vidéo{'s' if count > 1 else ''} de « {meilleur['nom']} »"}


def ecouter(audio_b64, mime=""):
    import transcription
    if not transcription.disponible():
        return {"ok": False, "message": "Whisper n'est pas prêt (modèle de transcription absent)."}
    ext = ".webm"
    if "ogg" in mime:
        ext = ".ogg"
    elif "mp4" in mime or "aac" in mime:
        ext = ".m4a"
    elif "wav" in mime:
        ext = ".wav"
    try:
        brut = base64.b64decode(audio_b64, validate=False)
    except ValueError:
        return {"ok": False, "message": "Audio illisible."}
    if len(brut) > 8 * 1024 * 1024:
        return {"ok": False, "message": "Enregistrement trop long."}
    with tempfile.TemporaryDirectory() as tmp:
        f = os.path.join(tmp, "voix" + ext)
        Path(f).write_bytes(brut)
        texte = transcription.dicter(f)
    if texte is None:
        return {"ok": False, "message": "La transcription a échoué."}
    return comprendre(texte, HOOKS["series"]())


def executer(d):
    a = d.get("action")
    if a == "monter":
        jid, err = HOOKS["start_job"](str(d.get("serie_id") or ""), max(1, min(int(d.get("count") or 1), 200)))
        if err:
            return {"ok": False, "erreur": err}
        return {"ok": True, "job": jid}
    if a in ("valider", "refuser"):
        return decider(str(d.get("id") or ""), a == "valider")
    return {"ok": False, "erreur": "Action inconnue"}


# ------------------------------------------------------------------
# Routes (appelées par server.py)
# ------------------------------------------------------------------
def etat():
    import transcription
    return {"reglages": reglages(), "en_attente": len(en_attente(detail=False)),
            "voix_ok": transcription.disponible(), "series": HOOKS["series"](),
            "sorties": [{"cid": s["cid"], "name": s["name"], "serie": s["serie"],
                         "campagne": s["campagne"]} for s in HOOKS["sorties"]()]}


def route(h, verbe, p, q):
    """Rend True si la route est la nôtre (et a répondu)."""
    if verbe == "GET":
        if p == "/api/outils/etat":
            return h.send_json(etat())
        if p == "/api/outils/revenus":
            return h.send_json(revenus((q.get("jours") or ["90"])[0]))
        if p == "/api/outils/validations":
            return h.send_json({"liste": en_attente()})
        m = re.fullmatch(r"/api/outils/job/([a-f0-9]{10})", p)
        if m:
            j = JOBS.get(m.group(1))
            return h.send_json(j) if j else h.send_err("Tâche inconnue", 404)
    else:
        d = h.body_json()
        if p == "/api/outils/reglage":
            return h.send_json(regler(**{k: d[k] for k in ("validation",) if k in d}))
        if p == "/api/outils/paiement":
            try:
                return h.send_json({"ok": True, "id": ajouter_paiement(d)})
            except ValueError as e:
                return h.send_err(str(e), 400)
        mp = re.fullmatch(r"/api/outils/paiement/(\d{1,9})/supprimer", p)
        if mp:
            supprimer_paiement(mp.group(1))
            return h.send_json({"ok": True})
        m = re.fullmatch(r"/api/outils/validation/([a-f0-9]{10})/(oui|non)", p)
        if m:
            r = decider(m.group(1), m.group(2) == "oui")
            return h.send_json(r, 200 if r.get("ok") else 400)
        if p == "/api/outils/doublons":
            return h.send_json({"job": lancer_scan()})
        if p == "/api/outils/variantes":
            if not HOOKS["sortie"](str(d.get("cid") or ""), str(d.get("name") or "")):
                return h.send_err("Vidéo introuvable", 404)
            return h.send_json({"job": lancer_variantes(str(d["cid"]), str(d["name"]),
                                                        d.get("n") or 1, d.get("mode") or "varier")})
        if p == "/api/outils/voix":
            return h.send_json(ecouter(d.get("audio") or "", d.get("mime") or ""))
        if p == "/api/outils/voix/executer":
            r = executer(d)
            return h.send_json(r, 200 if r.get("ok") else 400)
    return h.send_err("Not found", 404)
