"""LES IMAGES AUTO (28/11).

« Que le montage ajoute tout seul des petites images en overlay en
fonction de ce que je dis : si je parle de GTA 6, une image de GTA 6. Pas
en abuser, quelques fois par video, de maniere autonome, peu importe le
montage, sauf si je lui dis de pas le faire. »

Pour chaque clip ou l'on parle (une prise, ou un clip d'une serie qui
garde sa voix), une seule fois :
1. Claude lit ce qui est dit et CHOISIT 0 a 4 moments (`ia.images_choisir`) ;
2. Claude Code CHERCHE sur le web les pages ou se trouve l'image
   officielle de chaque sujet (`ia.images_pages`, WebSearch) ;
3. le plateau va chercher les images LUI-MEME (ce module) : l'image
   d'apercu de chaque page (`og:image`, celle que montrent les reseaux
   quand on colle le lien — c'est l'image que le site a choisie pour se
   presenter), l'image de l'article Wikipedia, les adresses directes ;
4. Claude REGARDE les candidates et garde la meilleure, ou aucune
   (`ia.images_garder`) : une image fausse est pire que pas d'image.

Range a cote de la serie : `series/<id>/images_auto/<clip>.json` et les
PNG. Les instants sont ceux de la transcription du clip (temps de la
piste son, comme les mots : `remixer` ajoute `depart_audio`). Le moteur
les pose comme les images par mot (au-dessus de la tete, jusqu'a la fin
de la phrase) : `remixer.process_clip` lit `pour(...)`.

Bibliotheque standard seulement. Les adresses viennent du web : seulement
http(s) vers une machine publique (jamais le reseau local), 8 Mo au plus.
"""
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

DOSSIER = "images_auto"
MAX_OCTETS = 8 * 1024 * 1024
MAX_PAGE = 1500 * 1024
DELAI = 12
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")
CANDIDATES_MAX = 4          # par sujet, montrees a Claude


def _cle(src):
    try:
        st = os.stat(src)
    except OSError:
        return ""
    return f"{Path(src).name}|{int(st.st_mtime)}|{st.st_size}"


def _nom(src):
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(src).stem)[:60] or "clip"
    return base + "-" + hashlib.sha1(str(Path(src).name).encode()).hexdigest()[:6]


def fiche(serie_dir, src):
    """Ce qui a ete trouve pour ce clip, ou None (jamais cherche, ou le
    clip a change depuis)."""
    f = Path(serie_dir) / DOSSIER / (_nom(src) + ".json")
    try:
        d = json.loads(f.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return d if d.get("cle") == _cle(src) else None


def pour(serie_dir, src):
    """Les images a poser sur ce clip : [(debut, fin, fichier PNG)], en
    temps de la transcription. Celles mises de cote (`off`) n'y sont pas."""
    d = fiche(serie_dir, src)
    out = []
    for x in (d or {}).get("images") or []:
        f = Path(serie_dir) / DOSSIER / str(x.get("fichier") or "")
        if not x.get("off") and f.is_file():
            out.append((float(x["debut"]), float(x["fin"]), str(f)))
    return out


def _public(url):
    """Une adresse http(s) vers une machine PUBLIQUE : une page du web ne
    doit jamais faire lire au plateau une adresse du reseau local."""
    try:
        u = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        # Le proxy filtrant de l'hote resout le nom lui-meme et refuse toute
        # adresse privee : ici on ne refuse que les adresses « en dur ».
        h = u.hostname.lower()
        if h == "localhost" or h.endswith((".local", ".internal", ".lan")):
            return False
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            return True
        return ip.is_global
    try:
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except (socket.gaierror, ValueError, UnicodeError):
        return False
    return True


def _lire(url, maxi, accepte=None):
    """(octets, type) ou (None, '')."""
    if not _public(url):
        return None, ""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accepte or "*/*"})
    # Deux essais : une page de l'App Store a repondu vide une fois sur deux
    # pendant l'essai du 28/11, puis normalement.
    for essai in range(2):
        try:
            with urllib.request.urlopen(req, timeout=DELAI) as r:
                # Une redirection vers le reseau local est refusee aussi.
                if not _public(r.geturl()):
                    return None, ""
                typ = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                data = r.read(maxi + 1)
                if data or essai:
                    return (data if len(data) <= maxi else None), typ
        except Exception:                                       # noqa: BLE001
            if essai:
                return None, ""
        time.sleep(0.8)
    return None, ""


_OG = re.compile(r"""<meta[^>]+(?:property|name)\s*=\s*["'](?:og:image(?::secure_url)?|twitter:image(?::src)?)["'][^>]*>""", re.I)
_CONTENT = re.compile(r"""content\s*=\s*["']([^"']+)["']""", re.I)


def images_de_page(url):
    """L'image d'apercu d'une page (og:image / twitter:image)."""
    data, typ = _lire(url, MAX_PAGE, "text/html,*/*")
    if not data:
        return []
    if typ.startswith("image/"):
        return [url]
    html = data.decode("utf-8", "replace")
    out = []
    for m in _OG.finditer(html):
        c = _CONTENT.search(m.group(0))
        if c:
            u = urllib.parse.urljoin(url, c.group(1).replace("&amp;", "&"))
            if u not in out:
                out.append(u)
    return out[:2]


def image_wikipedia(titre):
    """L'image principale de l'article Wikipedia anglais (API publique)."""
    if not titre:
        return []
    t = urllib.parse.quote(titre.strip().replace(" ", "_"), safe="")
    data, _ = _lire(f"https://en.wikipedia.org/api/rest_v1/page/summary/{t}", 300 * 1024,
                    "application/json")
    try:
        d = json.loads(data.decode("utf-8")) if data else {}
    except ValueError:
        return []
    src = ((d.get("originalimage") or {}).get("source")
           or (d.get("thumbnail") or {}).get("source") or "")
    return [src] if src else []


def preparer(data, dst, largeur=720):
    """N'importe quelle image (jpg, png, webp, gif) -> un PNG de `largeur`
    au plus, transparence gardee. -> (largeur, hauteur) ou None."""
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as t:
        t.write(data)
        tmp = t.name
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp, "-frames:v", "1",
                            "-vf", f"scale='min({largeur},iw)':-2", str(dst)], capture_output=True)
        if r.returncode != 0 or not Path(dst).is_file():
            return None
        p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height", "-of", "csv=p=0", str(dst)],
                           capture_output=True, text=True)
        w, h = (int(x) for x in p.stdout.strip().split(",")[:2])
        if w < 160 or h < 120:
            Path(dst).unlink(missing_ok=True)
            return None
        return w, h
    except (ValueError, OSError):
        return None
    finally:
        os.unlink(tmp)


def _vignette(png):
    """Le JPEG qu'on montre a Claude (360 de large, fond blanc)."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:s=16x16",
                        "-i", str(png), "-filter_complex",
                        "[1:v]scale=360:-2[i];[0:v][i]scale2ref[f][i2];[f][i2]overlay",
                        "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "pipe:1"],
                       capture_output=True)
    return r.stdout or None


def trouver(serie_dir, src, mots, contexte="", consignes="", retires=(), progres=None):
    """Cherche et range les images auto d'un clip. -> la fiche."""
    import ia
    dit = progres or (lambda m: None)
    dossier = Path(serie_dir) / DOSSIER
    dossier.mkdir(parents=True, exist_ok=True)
    nom = _nom(src)
    for vieux in dossier.glob(nom + "-*.png"):
        vieux.unlink(missing_ok=True)
    fiche_ = {"cle": _cle(src), "t": time.time(), "images": [], "essayes": []}
    dit("je choisis où mettre des images…")
    moments = ia.images_choisir(mots, contexte, consignes, retires)
    if moments:
        dit("je cherche les images sur le web (" + ", ".join(m["sujet"] for m in moments) + ")…")
        try:
            pages = ia.images_pages(moments)
        except ia.IAError:
            pages = {}
        cand = {}
        with tempfile.TemporaryDirectory() as tmp:
            for k, m in enumerate(moments, 1):
                p = pages.get(m["sujet"]) or next(
                    (v for s, v in pages.items() if s.lower() == m["sujet"].lower()), {})
                urls = image_wikipedia(m.get("wikipedia")) + list(p.get("images") or [])
                for page in p.get("pages") or []:
                    urls += images_de_page(page)
                vus, liste = set(), []
                for u in urls:
                    if u in vus or len(liste) >= CANDIDATES_MAX:
                        continue
                    vus.add(u)
                    data, typ = _lire(u, MAX_OCTETS, "image/*")
                    if not data or (typ and not typ.startswith("image/") and typ != "application/octet-stream"):
                        continue
                    f = Path(tmp) / f"{k}-{len(liste)}.png"
                    if preparer(data, f):
                        liste.append((u, f))
                cand[m["sujet"]] = liste
            dit("je regarde les images trouvées…")
            vues = {s: [_vignette(f) for _u, f in l] for s, l in cand.items() if l}
            try:
                garde = ia.images_garder(vues) if vues else {}
            except ia.IAError:
                garde = {}
            for k, m in enumerate(moments, 1):
                l = cand.get(m["sujet"]) or []
                i = garde.get(m["sujet"]) or 0
                if not (1 <= i <= len(l)):
                    fiche_["essayes"].append({"sujet": m["sujet"], "trouvees": len(l)})
                    continue
                u, f = l[i - 1]
                nomf = f"{nom}-{k}.png"
                (dossier / nomf).write_bytes(f.read_bytes())
                fiche_["images"].append({"debut": m["debut"], "fin": m["fin"], "sujet": m["sujet"],
                                         "fichier": nomf, "source": u[:400]})
    (dossier / (nom + ".json")).write_text(json.dumps(fiche_, ensure_ascii=False), "utf-8")
    return fiche_


def mettre_de_cote(serie_dir, src, sujet, off=True):
    """Retire (ou remet) une image auto d'un clip. -> la fiche."""
    d = fiche(serie_dir, src)
    if not d:
        raise FileNotFoundError("Aucune image auto sur ce clip")
    n = 0
    for x in d.get("images") or []:
        if not sujet or str(x.get("sujet") or "").lower() == str(sujet).lower():
            x["off"] = bool(off)
            n += 1
    if not n:
        raise FileNotFoundError(f"Pas d'image « {sujet} » sur ce clip")
    (Path(serie_dir) / DOSSIER / (_nom(src) + ".json")).write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    return d


def oublier(serie_dir, src):
    """Efface la fiche d'un clip : la prochaine generation recherchera."""
    (Path(serie_dir) / DOSSIER / (_nom(src) + ".json")).unlink(missing_ok=True)
    for f in (Path(serie_dir) / DOSSIER).glob(_nom(src) + "-*.png"):
        f.unlink(missing_ok=True)
