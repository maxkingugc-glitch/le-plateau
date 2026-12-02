"""Le CALQUE de la video exemple : ce que son monteur a pose PAR-DESSUS la
personne — une capture de l'app, un autocollant, un logo, un code — repris
et repose au meme moment sur NOTRE video.

Pourquoi (25/11) : en « montage on the spot », l'exemple ne servait qu'a
regler la taille des sous-titres. « Rien du montage de la video d'exemple a
ete garde… il y a telle image qui apparait, il faut que je reprenne cette
image-la et que je la mette sur le montage. » Trois temps :

1. CLAUDE SITUE (`ia.elements_exemple`) : il regarde l'exemple deux images
   par seconde et dit quels elements sont poses, ou et quand, a une
   demi-seconde et quelques pour cent pres.
2. LA MESURE PRECISE (`mesurer`) : la camera d'un talking head ne bouge
   pas. On fabrique donc une PLAQUE PROPRE (la mediane d'images prises
   quand rien n'est pose) et tout ce qui s'en ecarte durablement dans la
   zone designee EST l'element : ses bords au pixel, son entree et sa
   sortie au dixieme de seconde. La personne qui bouge fait aussi un
   ecart, mais ailleurs et pas longtemps : on ne garde que les taches qui
   tiennent dans la boite de Claude.
3. LA DECOUPE (`extraire`) : chaque element devient un petit film a fond
   TRANSPARENT (ProRes 4444), l'ecart a la plaque servant de masque. Son
   animation d'entree est dedans — on ne la refait pas, on la reprend.

A chaque video, `poser` replace les elements : au meme ENDROIT (fractions
de l'image, remonte si notre tete est plus haute) et au meme MOMENT, non
pas en secondes mais sur les MOTS — l'element qui arrive quand l'exemple
dit « free » arrive quand NOUS disons « free » (`carte_temps`).

Zero dependance : ffmpeg pour les images, Python pour le reste.
"""
import difflib
import os
import re
import subprocess
from pathlib import Path

A_LARG, A_FPS = 240, 10        # l'analyse se fait a mi-taille, 10 images/s
ECART = 26                     # niveaux de gris : au-dela, le pixel a change
MARGE_ZONE = 0.07              # on cherche un peu plus large que la boite de Claude
FICHIER = "calque-{}.mov"
VIGNETTE = "calque-{}.png"
MASQUE = "calque-{}-zone.pgm"


def _dims(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:format=duration", "-of", "csv=p=0:s=,", str(video)],
                       capture_output=True, text=True)
    try:
        v = [x for x in r.stdout.replace("\n", ",").split(",") if x.strip()]
        return int(v[0]), int(v[1]), float(v[2])
    except (ValueError, IndexError):
        return 0, 0, 0.0


def _images(video, w, h):
    """Toute la video en petites images RVB. En COULEUR : un logo vert sur
    un mur gris a la meme luminosite que lui, en gris il est invisible."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-an",
                        "-vf", f"fps={A_FPS},scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True)
    return r.stdout


def _personne(video, t0, t1, W, H):
    """Ou est la PERSONNE pendant que l'element est a l'ecran : un octet par
    pixel d'analyse, 1 = elle y est plus d'une image sur deux. Vision
    (macOS) ; ailleurs None, et une meche de cheveux peut rester.

    Sans ca, la tete de la personne de l'exemple — qui a bouge depuis la
    plaque — venait avec l'element : on aurait pose SES cheveux sur NOTRE
    video. Vision ne voit que ce qui est visible : un autocollant pose
    devant son front n'est pas « la personne », il est donc garde."""
    try:
        import detourage
        if not detourage.disponible():
            return None
        pas = max(0.25, (t1 - t0) / 8.0)
        w = 384
        h = int(round(H * w / float(W) / 2)) * 2
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t0:.2f}", "-t", f"{max(0.3, t1 - t0):.2f}",
                            "-i", str(video), "-an", "-vf", f"fps=1/{pas:.3f},scale={w}:{h}",
                            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True)
        taille = w * h * 3
        votes, n = [0] * (W * H), 0
        for i in range(len(r.stdout) // taille):
            data, mw, mh = detourage._masque_image(r.stdout[i * taille:(i + 1) * taille], w, h)
            if data is None:
                continue
            n += 1
            for y in range(H):
                o, om = y * W, (y * mh // H) * mw
                for x in range(W):
                    if data[om + x * mw // W] >= 128:
                        votes[o + x] += 1
        if not n:
            return None
        return bytes(1 if v * 2 > n else 0 for v in votes)
    except Exception:                                           # noqa: BLE001
        return None


def _instants_propres(elements, duree):
    """Des instants ou AUCUN element n'est a l'ecran, pour la plaque."""
    occ = sorted((float(e["debut"]), float(e["fin"])) for e in elements)
    trous, t = [], 0.0
    for a, b in occ:
        if a - t >= 0.9:
            trous.append((t, a))
        t = max(t, b)
    if duree - t >= 0.9:
        trous.append((t, duree))
    inst = []
    for a, b in trous:
        # Loin des bords du trou : Claude date a une demi-seconde pres.
        inst += [a + 1.0, (a + b) / 2, b - 1.0] if b - a >= 3.0 else [(a + b) / 2]
    return [round(x, 2) for x in inst][:15]


def _plaque_peinte(raw, N, W, H, elements):
    """UNE PLAQUE SANS INSTANT PROPRE (30/11). Dans l'exemple de « CapCut
    Long to Shorts », les logos Good / Better / Best et le titre sont a
    l'ecran de la premiere a la derniere image : aucun instant sans element,
    donc pas de plaque, donc RIEN n'etait repris. On la fabrique : la
    mediane de toute la video (la personne bouge, elle s'efface en partie),
    puis l'interieur des boites de Claude repeint d'apres ce qui les entoure
    (pour chaque pixel, les plus proches pixels hors boites sur sa ligne et
    sa colonne, ponderes par la distance). Un mur, une porte, un plafond se
    devinent tres bien ainsi ; un decor charge moins — d'ou le critere de
    STABILITE ajoute dans `mesurer` pour ce cas."""
    T = W * H * 3
    pas = max(1, N // 41)
    pris = [raw[k * T:(k + 1) * T] for k in range(0, N, pas)][:41]
    med = bytearray(T)
    n = len(pris)
    for i in range(T):
        med[i] = sorted(f[i] for f in pris)[n // 2]
    dans = bytearray(W * H)
    m = MARGE_ZONE / 2
    for e in elements:
        x0 = max(0, int((float(e["x"]) - m) * W))
        x1 = min(W, int((float(e["x"]) + float(e["l"]) + m) * W) + 1)
        y0 = max(0, int((float(e["y"]) - m) * H))
        y1 = min(H, int((float(e["y"]) + float(e["h"]) + m) * H) + 1)
        for y in range(y0, y1):
            dans[y * W + x0:y * W + x1] = b"\x01" * (x1 - x0)
    P = bytearray(med)
    for y in range(H):
        o = y * W
        for x in range(W):
            if not dans[o + x]:
                continue
            voisins = []
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                xx, yy, d = x + dx, y + dy, 1
                while 0 <= xx < W and 0 <= yy < H and dans[yy * W + xx]:
                    xx, yy, d = xx + dx, yy + dy, d + 1
                if 0 <= xx < W and 0 <= yy < H:
                    voisins.append(((yy * W + xx) * 3, 1.0 / d))
            if not voisins:
                continue
            tot = sum(p for _j, p in voisins)
            for c in range(3):
                P[(o + x) * 3 + c] = int(sum(med[j + c] * p for j, p in voisins) / tot)
    return bytes(P)


def mesurer(video, elements):
    """Precise chaque element : `t0`, `t1` (secondes) et `px` = [x, y, l, h]
    en pixels de la video, plus `zone` (les taches gardees, pour le masque).
    -> (elements mesures, instants de la plaque). Un element introuvable
    dans l'image est retire : Claude l'a peut-etre invente."""
    vw, vh, duree = _dims(video)
    if not vw or not elements:
        return [], []
    W = A_LARG
    H = int(round(vh * W / float(vw) / 2)) * 2
    raw = _images(video, W, H)
    T = W * H * 3
    N = len(raw) // T
    if N < 5:
        return [], []
    fr = lambda k: raw[k * T:(k + 1) * T]

    def change(F, i):
        """Le pixel `i` de l'image F s'ecarte-t-il de la plaque ?"""
        i *= 3
        return (abs(F[i] - P[i]) > ECART or abs(F[i + 1] - P[i + 1]) > ECART
                or abs(F[i + 2] - P[i + 2]) > ECART)
    inst = _instants_propres(elements, duree)
    peinte = not inst
    if inst:
        pl = [fr(min(N - 1, int(x * A_FPS))) for x in inst]
        P = bytes(sorted(v)[len(v) // 2] for v in zip(*pl))
    else:
        P = _plaque_peinte(raw, N, W, H, elements)
        inst = ("peinte", W, H, P)
    out = []
    for e in elements:
        ex, ey, el_, eh = (max(0.0, min(1.0, float(e[k]))) for k in ("x", "y", "l", "h"))
        cx0, cx1 = int(ex * W), min(W, int((ex + el_) * W) + 1)
        cy0, cy1 = int(ey * H), min(H, int((ey + eh) * H) + 1)
        if cx1 - cx0 < 3 or cy1 - cy0 < 3:
            continue
        # La fenetre de temps : une demi-seconde de chaque cote, sans
        # deborder sur l'element d'avant ni sur celui d'apres.
        autres = [o for o in elements if o is not e]
        lo = max([float(o["fin"]) for o in autres if float(o["fin"]) <= float(e["debut"]) + 0.01]
                 + [float(e["debut"]) - 0.6, 0.0])
        hi = min([float(o["debut"]) for o in autres if float(o["debut"]) >= float(e["fin"]) - 0.01]
                 + [float(e["fin"]) + 0.6, duree])
        ka, kb = int(lo * A_FPS), min(N, int(hi * A_FPS) + 1)
        pres = []
        for k in range(ka, kb):
            F, c = fr(k), 0
            for y in range(cy0, cy1):
                o = y * W
                c += sum(1 for x in range(cx0, cx1) if change(F, o + x))
            pres.append(c / float((cx1 - cx0) * (cy1 - cy0)))
        if not pres or max(pres) < 0.02:
            continue
        seuil = max(0.015, 0.3 * max(pres))
        best, cur = [], []
        for i, v in enumerate(pres):
            if v >= seuil:
                cur.append(ka + i)
                if len(cur) > len(best):
                    best = list(cur)
            else:
                cur = []
        if len(best) < 2:
            continue
        x0, x1 = max(0, int((ex - MARGE_ZONE) * W)), min(W, int((ex + el_ + MARGE_ZONE) * W) + 1)
        y0, y1 = max(0, int((ey - MARGE_ZONE) * H)), min(H, int((ey + eh + MARGE_ZONE) * H) + 1)
        zw, zh = x1 - x0, y1 - y0
        rect = e.get("forme") == "rectangle"
        if peinte:
            # Sans vraie plaque, la plaque peinte n'est qu'une estimation : un
            # pixel est a l'element s'il s'ecarte d'elle ET ne bouge pas
            # pendant que l'element est la (un logo pose ne bouge pas ; la
            # personne, si). D'abord l'image mediane de la periode.
            ech = best[::max(1, len(best) // 15)][:15]
            Fs = [fr(k) for k in ech]
            Fm = bytearray(T)
            for y in range(y0, y1):
                for x in range(x0, x1):
                    for c in range(3):
                        i = (y * W + x) * 3 + c
                        Fm[i] = sorted(F[i] for F in Fs)[len(Fs) // 2]
            M = [0] * (zw * zh)
            M_tous = None
            bornes = [None, None]           # l'echange avec le voisin d'avant / d'apres
            fixe = [0] * (zw * zh)          # le pixel ne bouge pas pendant l'element

            def tient(Fx, Ref, i):
                return sum(1 for F in Fx if abs(F[i] - Ref[i]) <= 14 and abs(F[i + 1] - Ref[i + 1]) <= 14
                           and abs(F[i + 2] - Ref[i + 2]) <= 14) >= 0.85 * len(Fx)
            for y in range(y0, y1):
                o, oz = y * W, (y - y0) * zw - x0
                for x in range(x0, x1):
                    if tient(Fs, Fm, (o + x) * 3):
                        fixe[oz + x] = 1
                        if change(Fm, o + x):
                            M[oz + x] = 1
            # Ce que la plaque peinte devine mal (une porte, des cheveux)
            # passait pour l'element : le logo VN venait avec un bout de mur
            # et de visage. Deux signaux plus surs, quand ils existent.
            boite = lambda o: (float(o["x"]), float(o["y"]), float(o["x"]) + float(o["l"]),
                               float(o["y"]) + float(o["h"]))
            a0 = boite(e)

            def recouvre(o):
                b0 = boite(o)
                ix = max(0.0, min(a0[2], b0[2]) - max(a0[0], b0[0]))
                iy = max(0.0, min(a0[3], b0[3]) - max(a0[1], b0[1]))
                return ix * iy >= 0.3 * min(float(e["l"]) * float(e["h"]), float(o["l"]) * float(o["h"]))
            voisins = [o for o in autres if recouvre(o)
                       and (float(o["fin"]) <= float(e["debut"]) + 0.3 or float(o["debut"]) >= float(e["fin"]) - 0.3)]
            # L'INSTANT EXACT DE L'ECHANGE (30/11) : la presence mesuree
            # contre la plaque peinte ne baisse pas a l'echange (les deux
            # logos s'ecartent du mur), le film debordait donc de 0,2 s sur
            # le logo suivant — un carre beige et un titre a moitie efface a
            # chaque changement. L'echange est l'image ou la boite change le
            # plus d'un coup, entre la fin dite par Claude et le debut du
            # suivant.
            def bascule(a, b):
                pts_ = [(y * W + x) * 3 for y in range(cy0, cy1, 2) for x in range(cx0, cx1, 2)]
                meil, kk = -1, None
                for k in range(max(1, int(a * A_FPS)), min(N, int(b * A_FPS) + 1)):
                    F, G = fr(k), fr(k - 1)
                    v = sum(abs(F[i] - G[i]) + abs(F[i + 1] - G[i + 1]) + abs(F[i + 2] - G[i + 2]) for i in pts_)
                    if v > meil:
                        meil, kk = v, k
                return kk / float(A_FPS) if kk is not None else None
            for o in voisins:
                if float(o["debut"]) >= float(e["fin"]) - 0.3:
                    s_ = bascule(float(e["fin"]) - 0.6, float(o["debut"]) + 0.6)
                    if s_ is not None:
                        bornes[1] = s_ if bornes[1] is None else min(bornes[1], s_)
                else:
                    s_ = bascule(float(o["fin"]) - 0.6, float(e["debut"]) + 0.6)
                    if s_ is not None:
                        bornes[0] = s_ if bornes[0] is None else max(bornes[0], s_)
            # 1. UN TEXTE DONT ON CONNAIT LA COULEUR (le titre rouge, les
            #    etiquettes blanches) : seulement sa couleur, et le contour
            #    sombre qui la borde (2 pixels d'analyse).
            if e.get("nature") == "texte" and re.fullmatch(r"#[0-9a-fA-F]{6}", str(e.get("couleur") or "")):
                cr, cg, cb = (int(e["couleur"][k:k + 2], 16) for k in (1, 3, 5))
                coul, sombre = [0] * (zw * zh), [0] * (zw * zh)
                for y in range(y0, y1):
                    for x in range(x0, x1):
                        i, j = (y * W + x) * 3, (y - y0) * zw + x - x0
                        r_, g_, b_ = Fm[i], Fm[i + 1], Fm[i + 2]
                        coul[j] = int(abs(r_ - cr) + abs(g_ - cg) + abs(b_ - cb) <= 150)
                        sombre[j] = int(0.3 * r_ + 0.59 * g_ + 0.11 * b_ < 75)
                pres_c = [0] * (zw * zh)
                for j in range(zw * zh):
                    if coul[j]:
                        yy, xx = divmod(j, zw)
                        for ny in range(max(0, yy - 2), min(zh, yy + 3)):
                            for nx in range(max(0, xx - 2), min(zw, xx + 3)):
                                pres_c[ny * zw + nx] = 1
                M = [m & (c | (s & q)) for m, c, s, q in zip(M, coul, sombre, pres_c)]
                e = dict(e, _serre=1)
            # 2. UN ELEMENT REMPLACE AU MEME ENDROIT (CapCut -> Claude ->
            #    Adobe Express) : ce qui CHANGE a l'echange est l'element ; le
            #    mur et l'etiquette dessous ne changent pas. Un pixel qui bouge
            #    dans l'une des deux periodes est la personne (elle a bouge
            #    entre les deux), pas le logo.
            elif voisins:
                diff_un, diff_tous = [0] * (zw * zh), [1] * (zw * zh)
                for o in voisins:
                    oa, ob = float(o["debut"]) + 0.3, float(o["fin"]) - 0.3
                    ks = list(range(int(oa * A_FPS), min(N, int(ob * A_FPS) + 1)))
                    ks = ks[::max(1, len(ks) // 9)][:9]
                    if not ks:
                        continue
                    Os = [fr(k) for k in ks]
                    Om = bytearray(T)
                    for y in range(y0, y1):
                        for x in range(x0, x1):
                            i = (y * W + x) * 3
                            for c in range(3):
                                Om[i + c] = sorted(F[i + c] for F in Os)[len(Os) // 2]
                    for y in range(y0, y1):
                        for x in range(x0, x1):
                            i, j = (y * W + x) * 3, (y - y0) * zw + x - x0
                            d = bool(fixe[j] and tient(Os, Om, i)
                                     and any(abs(Fm[i + c] - Om[i + c]) > ECART for c in range(3)))
                            diff_un[j] |= d
                            diff_tous[j] &= d
                # Un logo plein (carre) : l'union des logos echanges est son
                # carre. Un logo decoupe : ce qui differe de TOUS ses voisins.
                M_tous = diff_tous
                if not rect and e.get("nature") == "image":
                    # Claude dit « rectangle » ou « libre » au hasard pour une
                    # icone d'app (deux lectures, deux reponses) : decoupee en
                    # « libre », CapCut sortait troue. L'image tranche : un
                    # logo qui remplit son carre est une icone pleine.
                    S_ = set(j for j, (m, u) in enumerate(zip(M, diff_un)) if m and u)
                    if S_:
                        # On rogne les lignes et colonnes presque vides (la
                        # personne, un bout de mur) avant de juger.
                        qx0, qx1 = min(j % zw for j in S_), max(j % zw for j in S_) + 1
                        qy0, qy1 = min(j // zw for j in S_), max(j // zw for j in S_) + 1
                        lig = lambda y_: sum(1 for x_ in range(qx0, qx1) if y_ * zw + x_ in S_) / float(qx1 - qx0)
                        col = lambda x_: sum(1 for y_ in range(qy0, qy1) if y_ * zw + x_ in S_) / float(qy1 - qy0)
                        for _ in range(4):
                            while qy1 - qy0 > 6 and lig(qy0) < 0.5:
                                qy0 += 1
                            while qy1 - qy0 > 6 and lig(qy1 - 1) < 0.5:
                                qy1 -= 1
                            while qx1 - qx0 > 6 and col(qx0) < 0.5:
                                qx0 += 1
                            while qx1 - qx0 > 6 and col(qx1 - 1) < 0.5:
                                qx1 -= 1
                        lx, ly = qx1 - qx0, qy1 - qy0
                        dedans_ = sum(1 for y_ in range(qy0, qy1) for x_ in range(qx0, qx1) if y_ * zw + x_ in S_)
                        boite_c = (cx1 - cx0) * (cy1 - cy0)
                        if (dedans_ >= 0.8 * lx * ly and 0.7 <= lx / float(ly) <= 1.4
                                and lx * ly >= 0.25 * boite_c):
                            rect = True
                            e = dict(e, forme="rectangle")
                M = diff_un if rect else [m & q for m, q in zip(M, diff_tous)]
                if not rect and e.get("nature") == "image":
                    # Un logo DECOUPE (ChatGPT : un noeud noir sur rien)
                    # gardait des bouts de mur que la plaque peinte devinait
                    # mal. Ce qui a la couleur du mur JUSTE AUTOUR de sa boite
                    # (la mediane de son pourtour) n'est pas le logo.
                    tour = []
                    for x in range(x0, x1):
                        for y in (y0, y1 - 1):
                            i = (y * W + x) * 3
                            tour.append((Fm[i], Fm[i + 1], Fm[i + 2]))
                    for y in range(y0, y1):
                        for x in (x0, x1 - 1):
                            i = (y * W + x) * 3
                            tour.append((Fm[i], Fm[i + 1], Fm[i + 2]))
                    mur_ = tuple(sorted(c[j] for c in tour)[len(tour) // 2] for j in range(3))
                    for y in range(y0, y1):
                        for x in range(x0, x1):
                            j = (y - y0) * zw + x - x0
                            i = (y * W + x) * 3
                            if M[j] and sum(abs(Fm[i + c] - mur_[c]) for c in range(3)) <= 2 * ECART + 20:
                                M[j] = 0
                    e = dict(e, _serre=1)        # sans air autour : l'air, c'est le mur
        else:
            acc = [0] * (zw * zh)
            for k in best:
                F = fr(k)
                for y in range(y0, y1):
                    o, oz = y * W, (y - y0) * zw - x0
                    for x in range(x0, x1):
                        if change(F, o + x):
                            acc[oz + x] += 1
            # Un rectangle plein est la presque tout le temps ; un element
            # decoupe peut s'animer, arriver piece par piece : on est large.
            need = max(2, (0.6 if rect else 0.12) * len(best))
            M = [1 if v >= need else 0 for v in acc]
        if not rect and not peinte:
            qui = _personne(video, best[0] / float(A_FPS), (best[-1] + 1) / float(A_FPS), W, H)
            if qui:
                # Le masque de Vision colle a la personne ; ce qui a change
                # deborde d'un lisere (elle a bouge). On l'elargit de 5
                # pixels, en deux passes (lignes puis colonnes).
                R = 5
                z = [qui[(y0 + i // zw) * W + x0 + i % zw] for i in range(zw * zh)]
                h1 = [1 if any(z[y * zw + max(0, x - R):y * zw + min(zw, x + R + 1)]) else 0
                      for y in range(zh) for x in range(zw)]
                for x in range(zw):
                    col = [h1[y * zw + x] for y in range(zh)]
                    for y in range(zh):
                        if M[y * zw + x] and any(col[max(0, y - R):min(zh, y + R + 1)]):
                            M[y * zw + x] = 0
        lab, garde = [0] * (zw * zh), []
        for i0 in range(zw * zh):
            if not M[i0] or lab[i0]:
                continue
            pile, pts = [i0], []
            lab[i0] = 1
            while pile:
                i = pile.pop()
                pts.append(i)
                yy, xx = divmod(i, zw)
                for ny in (yy - 1, yy, yy + 1):
                    if 0 <= ny < zh:
                        for nx in (xx - 1, xx, xx + 1):
                            if 0 <= nx < zw:
                                j = ny * zw + nx
                                if M[j] and not lab[j]:
                                    lab[j] = 1
                                    pile.append(j)
            if len(pts) < 5:
                continue
            # Un trait fin et long (le contour d'une epaule, l'arete d'une
            # porte) n'est pas un element : il ne remplit pas sa boite.
            lx = max(i % zw for i in pts) - min(i % zw for i in pts) + 1
            ly = max(i // zw for i in pts) - min(i // zw for i in pts) + 1
            if len(pts) < 0.12 * lx * ly and max(lx, ly) >= 12 and len(pts) < 300:
                continue
            # La tache est-elle DANS la boite de Claude ? La tete de la
            # personne, qui a bouge, fait une tache qui en sort par le bas.
            ok = lambda i, m=0: (cx0 - m <= x0 + i % zw < cx1 + m and cy0 - m <= y0 + i // zw < cy1 + m)
            dedans = sum(1 for i in pts if ok(i))
            if dedans >= 0.6 * len(pts):
                garde += pts
            elif dedans >= 0.25 * len(pts):
                # A cheval : deux elements qui se touchent (un logo pose
                # sur son slogan) ne font qu'une tache. On garde la part
                # qui est chez nous, a 3 pixels pres.
                garde += [i for i in pts if ok(i, 3)]
        if not garde:
            continue
        gs = set(garde)
        bx0, bx1 = min(i % zw for i in garde), max(i % zw for i in garde) + 1
        by0, by1 = min(i // zw for i in garde), max(i // zw for i in garde) + 1
        if rect:
            # Les bords d'un rectangle : on rogne tant qu'une ligne ou une
            # colonne du bord n'est pas pleine aux deux tiers.
            plein_l = lambda y: sum(1 for x in range(bx0, bx1) if (y * zw + x) in gs) / float(max(1, bx1 - bx0))
            plein_c = lambda x: sum(1 for y in range(by0, by1) if (y * zw + x) in gs) / float(max(1, by1 - by0))
            for _ in range(3):
                while by1 - by0 > 4 and plein_l(by0) < 0.66:
                    by0 += 1
                while by1 - by0 > 4 and plein_l(by1 - 1) < 0.66:
                    by1 -= 1
                while bx1 - bx0 > 4 and plein_c(bx0) < 0.66:
                    bx0 += 1
                while bx1 - bx0 > 4 and plein_c(bx1 - 1) < 0.66:
                    bx1 -= 1
        rayon = 0.0
        if rect and peinte and bx1 - bx0 > 8 and by1 - by0 > 8:
            # Le bord de la boite est un melange logo/mur : un pixel de moins,
            # puis on rogne chaque bord tant qu'il ressemble au mur (plus de
            # la moitie de sa ligne proche de la plaque) — CapCut gardait un
            # liseré beige tout autour.
            bx0, bx1, by0, by1 = bx0 + 1, bx1 - 1, by0 + 1, by1 - 1
            mur = lambda xx, yy: not change(Fm, (y0 + yy) * W + x0 + xx)
            for _ in range(3):
                while by1 - by0 > 8 and sum(mur(xx, by0) for xx in range(bx0, bx1)) > 0.5 * (bx1 - bx0):
                    by0 += 1
                while by1 - by0 > 8 and sum(mur(xx, by1 - 1) for xx in range(bx0, bx1)) > 0.5 * (bx1 - bx0):
                    by1 -= 1
                while bx1 - bx0 > 8 and sum(mur(bx0, yy) for yy in range(by0, by1)) > 0.5 * (by1 - by0):
                    bx0 += 1
                while bx1 - bx0 > 8 and sum(mur(bx1 - 1, yy) for yy in range(by0, by1)) > 0.5 * (by1 - by0):
                    bx1 -= 1
        if rect and peinte and e.get("nature") == "image":
            # LES COINS ARRONDIS d'une icone d'app (30/11) : coupee au carre,
            # elle gardait le mur dans ses quatre coins. On mesure le coin :
            # le nombre de pas en diagonale avant de toucher l'icone donne le
            # rayon (d / (1 - 1/V2) ~ 3,4 d). Lu sur ce qui differe de TOUS
            # les logos echanges : l'union garde le carre du voisin (Canva)
            # dans les coins de VN.
            coin = (lambda i: bool(M_tous[i])) if M_tous else (lambda i: i in gs)
            pas_ = []
            for sx, sy, cx_, cy_ in ((1, 1, bx0, by0), (-1, 1, bx1 - 1, by0),
                                     (1, -1, bx0, by1 - 1), (-1, -1, bx1 - 1, by1 - 1)):
                d = 0
                while d < min(bx1 - bx0, by1 - by0) // 3 and not coin((cy_ + sy * d) * zw + cx_ + sx * d):
                    d += 1
                pas_.append(d)
            pas_.sort()
            if pas_[1] >= 1:
                rayon = min(0.5, 3.4 * (pas_[1] + pas_[2]) / 2.0 / max(1, min(bx1 - bx0, by1 - by0)))
            elif 0.8 <= (bx1 - bx0) / float(by1 - by0) <= 1.25:
                # Rogne au ras du logo, le coin ne se mesure plus : une icone
                # carree d'app a les coins d'une icone d'iPhone.
                rayon = 0.22
        k = vw / float(W)
        m = 0 if rect else 3          # un peu d'air autour d'une forme decoupee
        px = [max(0, int((x0 + bx0 - m) * k)), max(0, int((y0 + by0 - m) * k))]
        px += [min(vw - px[0], int((bx1 - bx0 + 2 * m) * k)), min(vh - px[1], int((by1 - by0 + 2 * m) * k))]
        px = [v // 2 * 2 for v in px]
        if px[2] < 16 or px[3] < 16:
            continue
        f = dict(e)
        f["t0"], f["t1"] = round(best[0] / float(A_FPS), 2), round((best[-1] + 1) / float(A_FPS), 2)
        if peinte and e.get("nature") in ("texte", "image"):
            # UN ELEMENT FIXE EST PRIS EN UNE IMAGE (30/11 puis 01/12, « c'est
            # tout glitchy ») : son film rejouait l'exemple image par image —
            # bords qui scintillent (le masque refait a chaque image), cheveux
            # qui passent dans le coin d'un logo, et l'image de l'echange des
            # logos ou les etiquettes passaient sur un fond beige. Un element
            # qu'on a reconnu parce qu'il NE BOUGE PAS (`fixe`) se prend donc
            # en une seule image : la MEDIANE de sa periode (`extraire`), qui
            # efface une main ou une image ratee. Elle tient a l'ecran.
            f["fige"] = "mediane"
        if peinte:
            if bornes[0] is not None:
                f["t0"] = round(bornes[0], 2)
            if bornes[1] is not None:
                f["t1"] = round(bornes[1], 2)
                # L'image d'analyse `t1` montre DEJA le suivant : le film
                # s'arrete a l'image d'avant (+ une image de la video) et sa
                # derniere image tient jusqu'a l'arrivee du suivant.
                f["film_fin"] = round(bornes[1] - 1.0 / A_FPS + 0.034, 3)
        f["px"] = px
        if peinte and rect:
            # L'image mediane du logo : `_caler_boites` y cale sa boite et lit
            # ses coins.
            f["_fm"] = (Fm, W, H, P)
        if rayon:
            f["rayon"] = round(rayon, 3)
        if not rect:
            # Le masque de zone, a la taille d'analyse : les taches gardees,
            # grossies de 3 pixels. Tout ce qui est hors d'elles (une meche
            # de cheveux, un reflet sur la porte) sera transparent.
            z = bytearray(W * H)
            g = 1 if e.get("_serre") else 3      # un texte serre sur sa couleur : pas d'air
            for i in garde:
                yy, xx = y0 + i // zw, x0 + i % zw
                for ny in range(max(0, yy - g), min(H, yy + g + 1)):
                    o = ny * W
                    for nx in range(max(0, xx - g), min(W, xx + g + 1)):
                        z[o + nx] = 255
            f["_zone"] = (W, H, bytes(z))
        out.append(f)
    if peinte:
        _caler_boites(out, vw / float(W))
    return out, inst


def _caler_boites(els, k=1.0):
    """CHAQUE ICONE CALEE SUR SES BORDS, SES COINS MESURES (01/12).

    Les icones de l'exemple n'ont PAS la meme taille d'un echange a l'autre
    (CapCut 84 pixels, Claude 90, Adobe Express 105 — mesure a la loupe) :
    chacune garde la sienne. Mais la boite mesuree debordait d'un bord ou de
    l'autre (une bande de mur, un coin beige), et les coins etaient devines :
    VN est un carre a coins VIFS qu'on arrondissait. Sur l'image mediane du
    logo, on glisse sa boite de quelques pixels la ou ses quatre cotes
    tombent sur un BORD (dedans le logo, dehors le mur), puis on lit ses
    coins : un coin arrondi laisse voir le mur."""
    for o in els:
        fm = o.get("_fm")
        if o.get("forme") != "rectangle" or not fm or not o.get("px"):
            continue
        F, W_, H_, P_ = fm
        sw, sh = max(4, int(round(o["px"][2] / k))), max(4, int(round(o["px"][3] / k)))
        carre = 0.8 <= sw / float(sh) <= 1.25
        if carre:
            # Une icone d'app est un CARRE : VN, mesure 78 x 88, prenait le
            # haut de son etiquette.
            sw = sh = (sw + sh) // 2

        def px_(x_, y_):
            x_, y_ = max(0, min(W_ - 1, x_)), max(0, min(H_ - 1, y_))
            i_ = (y_ * W_ + x_) * 3
            return F[i_], F[i_ + 1], F[i_ + 2]

        def ecart(a_, b_):
            return abs(a_[0] - b_[0]) + abs(a_[1] - b_[1]) + abs(a_[2] - b_[2])

        def plaque_(x_, y_):
            x_, y_ = max(0, min(W_ - 1, x_)), max(0, min(H_ - 1, y_))
            i_ = (y_ * W_ + x_) * 3
            return P_[i_], P_[i_ + 1], P_[i_ + 2]

        def bord(xi, yi, xo, yo):
            # Un BORD du logo : dedans differe de dehors, ET dehors ressemble
            # au fond (la plaque). Sans la seconde condition, le liseré noir
            # INTERIEUR de VN battait son vrai bord blanc sur mur beige.
            dehors = px_(xo, yo)
            if ecart(dehors, plaque_(xo, yo)) > 3 * ECART:
                return 0
            return ecart(px_(xi, yi), dehors)

        def score(ax, ay, l_, h_):
            s_ = 0
            for x_ in range(ax + 2, ax + l_ - 2):
                s_ += bord(x_, ay, x_, ay - 1) + bord(x_, ay + h_ - 1, x_, ay + h_)
            for y_ in range(ay + 2, ay + h_ - 2):
                s_ += bord(ax, y_, ax - 1, y_) + bord(ax + l_ - 1, y_, ax + l_, y_)
            return s_ / float(2 * (l_ + h_))
        bx, by = int(round(o["px"][0] / k)), int(round(o["px"][1] / k))
        # La position ET la taille, a 3 pixels d'analyse pres : un bord
        # franc vaut mieux que la mesure d'avant.
        r_ = 6 if carre else 3
        meil = max(((score(bx + dx, by + dy, sw + dl, sh + dl), -abs(dx) - abs(dy) - abs(dl), dx, dy, dl)
                    for dl in range(-r_, r_ + 1) for dy in range(-r_, r_ + 1) for dx in range(-r_, r_ + 1)))
        ax, ay, l_, h_ = bx + meil[2], by + meil[3], sw + meil[4], sh + meil[4]
        pas_ = []
        for sx, sy, x_, y_ in ((1, 1, ax, ay), (-1, 1, ax + l_ - 1, ay),
                               (1, -1, ax, ay + h_ - 1), (-1, -1, ax + l_ - 1, ay + h_ - 1)):
            dehors = px_(x_ - sx, y_ - sy)
            d_ = 0
            while d_ < l_ // 3 and ecart(px_(x_ + sx * d_, y_ + sy * d_), dehors) <= 3 * ECART:
                d_ += 1
            pas_.append(d_)
        pas_.sort()
        o["rayon"] = round(min(0.45, 3.4 * (pas_[1] + pas_[2]) / 2.0 / max(1, l_)), 3) if pas_[1] >= 1 else 0
        o["px"] = [int(ax * k) // 2 * 2, int(ay * k) // 2 * 2, int(l_ * k) // 2 * 2, int(h_ * k) // 2 * 2]


def extraire(video, elements, dossier, instants):
    """Decoupe chaque element mesure dans `dossier` : un film a fond
    transparent et une vignette. Pose `fichier` et `vignette` (des NOMS).
    -> les elements reellement ecrits."""
    dossier = Path(dossier)
    dossier.mkdir(parents=True, exist_ok=True)
    for vieux in list(dossier.glob("calque-*")):
        try:
            vieux.unlink()
        except OSError:
            pass
    vw, vh, _d = _dims(video)
    plaque = dossier / "calque-plaque.png"
    if isinstance(instants, tuple) and instants and instants[0] == "peinte":
        # La plaque PEINTE de `mesurer` (aucun instant sans element) : on
        # l'agrandit a la taille de la video. Floue, mais un mur l'est aussi.
        _x, pw, ph, pb = instants
        pp = dossier / "calque-plaque.ppm"
        pp.write_bytes(b"P6\n%d %d\n255\n" % (pw, ph) + pb)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(pp), "-vf",
                        f"scale={vw}:{vh}:flags=bicubic", "-frames:v", "1", str(plaque)], capture_output=True)
        pp.unlink(missing_ok=True)
    else:
        inst = list(instants)
        while 0 < len(inst) < 3:
            inst.append(inst[-1])
        cmd = ["ffmpeg", "-v", "error", "-y"]
        for x in inst:
            cmd += ["-ss", f"{x:.2f}", "-i", str(video)]
        cmd += ["-filter_complex", "".join(f"[{i}:v]" for i in range(len(inst))) + f"xmedian=inputs={len(inst)}",
                "-frames:v", "1", str(plaque)]
        subprocess.run(cmd, capture_output=True)
    out = []
    for n, e in enumerate(elements, 1):
        x, y, w, h = e["px"]
        d = max(0.2, float(e.get("film_fin") or e["t1"]) - e["t0"])
        dst = dossier / FICHIER.format(n)
        src, ss = str(video), f"{float(e['t0']):.2f}"
        if e.get("fige") is not None:
            # La MEDIANE de neuf images de sa periode (voir `mesurer`).
            a_, b_ = float(e["t0"]) + 0.1, float(e.get("film_fin") or e["t1"]) - 0.1
            if b_ <= a_:
                b_ = a_ + 0.01
            fixe_png = dossier / f"calque-{n}-fixe.png"
            cmd = ["ffmpeg", "-v", "error", "-y"]
            for k_ in range(9):
                cmd += ["-ss", f"{a_ + (b_ - a_) * k_ / 8.0:.3f}", "-i", str(video)]
            cmd += ["-filter_complex", "".join(f"[{k_}:v]" for k_ in range(9)) + "xmedian=inputs=9",
                    "-frames:v", "1", str(fixe_png)]
            subprocess.run(cmd, capture_output=True)
            if fixe_png.is_file():
                src, ss = str(fixe_png), "0"

        zone = e.pop("_zone", None)
        if e.get("forme") != "rectangle" and plaque.is_file() and zone:
            zp = dossier / MASQUE.format(n)
            zp.write_bytes(b"P5\n%d %d\n255\n" % (zone[0], zone[1]) + zone[2])
            fc = (f"[0:v]crop={w}:{h}:{x}:{y},split[e][e2];[1:v]crop={w}:{h}:{x}:{y}[p];"
                  f"[e2][p]blend=all_mode=difference:shortest=1,format=gbrp,extractplanes=r+g+b[r][g][b];"
                  f"[r][g]blend=all_mode=lighten[rg];[rg][b]blend=all_mode=lighten,"
                  # 16 = le grain de la compression ; au-dela de 38 c'est plein.
                  f"lut=y='clip((val-16)*255/22\\,0\\,255)',"
                  # Ouvrir (un trait d'un pixel disparait) puis fermer (un
                  # trou dans l'element se rebouche).
                  f"erosion,dilation,dilation,dilation,erosion,erosion[m0];"
                  f"[2:v]scale={vw}:{vh}:flags=bilinear,crop={w}:{h}:{x}:{y},format=gray[z];"
                  f"[m0][z]blend=all_mode=darken:shortest=1,gblur=sigma=0.7[m];"
                  f"[e][m]alphamerge,format=yuva444p10le[o]")
            cmd = ["ffmpeg", "-v", "error", "-y", "-ss", ss, "-t", f"{d:.2f}", "-i", src,
                   "-loop", "1", "-i", str(plaque), "-loop", "1", "-i", str(zp),
                   "-filter_complex", fc, "-map", "[o]"]
            if e.get("fige") is not None:
                cmd += ["-frames:v", "1"]      # une image, qui tient (voir `mesurer`)
        else:
            vf = f"crop={w}:{h}:{x}:{y}"
            if e.get("rayon"):
                # Une icone aux coins arrondis : les coins deviennent
                # transparents (voir `mesurer`).
                R = max(2, int(float(e["rayon"]) * min(w, h)))
                vf += (f",format=yuva444p,geq=lum='p(X,Y)':cb='p(X,Y)':cr='p(X,Y)':"
                       f"a='255*lte(hypot(max(0,max({R}-X,X-(W-1-{R}))),max(0,max({R}-Y,Y-(H-1-{R})))),{R})'")
            cmd = ["ffmpeg", "-v", "error", "-y", "-ss", ss, "-t", f"{d:.2f}", "-i", src,
                   "-vf", vf + ",format=yuva444p10le"]
            if e.get("fige") is not None:
                cmd += ["-frames:v", "1"]
        r = subprocess.run(cmd + ["-an", "-c:v", "prores_ks", "-profile:v", "4444", str(dst)],
                           capture_output=True)
        if r.returncode != 0 or not dst.is_file() or dst.stat().st_size < 500:
            continue
        vg = dossier / VIGNETTE.format(n)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{0 if e.get('fige') is not None else d * 0.6:.2f}", "-i", str(dst),
                        "-frames:v", "1", str(vg)], capture_output=True)
        f = {k: v for k, v in e.items() if not k.startswith("_")}
        f["fichier"], f["vignette"] = dst.name, (vg.name if vg.is_file() else "")
        f["id"] = n
        out.append(f)
    for tmp in list(dossier.glob("calque-*-zone.pgm")) + list(dossier.glob("calque-*-fixe.png")):
        try:
            tmp.unlink()
        except OSError:
            pass
    return out


# ------------------------------------------------------------------
# Le MEME MOMENT : sur les mots, pas sur les secondes
# ------------------------------------------------------------------
_norme = lambda w: re.sub(r"[^a-z0-9àâçéèêëîïôûùüÿœ]", "", str(w).lower())


_LIAISON = {"this", "that", "with", "have", "your", "what", "just", "like", "from", "they",
            "were", "will", "when", "then", "them", "there", "here", "also", "some", "very",
            "into", "about", "dans", "pour", "avec", "mais", "plus", "tout", "cest", "elle",
            "nous", "vous", "sont", "être", "fait", "comme", "quand", "donc", "its",
            "dont", "cant", "know", "really", "going", "gonna"}


def carte_temps(mots_ex, mots_nous, duree_ex, duree_nous):
    """Une fonction instant de l'exemple -> instant de notre video.

    Les deux videos disent (a peu pres) le meme texte : chaque mot commun
    est un point d'ancrage, dans l'ordre. Entre deux ancrages on avance au
    prorata. Sans assez de mots communs (un autre script, une autre
    langue), il ne reste que les deux bouts : tout se place au prorata."""
    a = [_norme(m[0]) for m in mots_ex]
    b = [_norme(m[0]) for m in mots_nous]
    pts = [(0.0, 0.0)]
    if a and b:
        sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
        for blk in sm.get_matching_blocks():
            # Un mot seul de trois lettres (« the », « you ») s'apparie
            # n'importe ou : il faut une suite, ou un mot qui pese.
            # (30/11) « best » (4 lettres) comptait pour rien : dans
            # « good / better / best », les changements de logos tombaient
            # au prorata entre deux « better ». Un mot de 4 lettres qui
            # n'est pas un mot de liaison compte maintenant.
            if blk.size >= 2 or (blk.size == 1 and (len(a[blk.a]) >= 6 or (
                    len(a[blk.a]) >= 4 and a[blk.a] not in _LIAISON))):
                for k in range(blk.size):
                    te, tn = float(mots_ex[blk.a + k][1]), float(mots_nous[blk.b + k][1])
                    if te > pts[-1][0] + 0.01 and tn >= pts[-1][1]:
                        pts.append((te, tn))
    de, dn = max(duree_ex, pts[-1][0] + 0.01), max(duree_nous, pts[-1][1])
    pts.append((de, dn))

    def f(t):
        t = max(0.0, min(float(t), de))
        for (e0, n0), (e1, n1) in zip(pts, pts[1:]):
            if t <= e1:
                return n0 + (n1 - n0) * (t - e0) / max(1e-6, e1 - e0)
        return dn
    f.ancrages = len(pts) - 2
    return f


# Fonctionnalité ajoutée : un element repris DECLENCHE PAR CE QUI EST DIT
# (`declencheur` sur l'element, 27/11). Au lieu de son moment fixe de
# l'exemple, il arrive quand NOUS disons un mot ou une phrase.
# `declencheur` = des formules separees par des virgules (« ember » ;
# « rip pack, open pack »). Une formule d'UN mot declenche a chaque fois
# que le mot est dit ; une formule de plusieurs mots declenche UNE fois par
# phrase qui les contient tous, dans n'importe quel ordre (« rip a pack »,
# « rip collectible packs », « packs to rip »). Un mot compte aussi avec
# une fin en plus (« pack » -> « packs »). Les petits mots ne comptent pas.
_PETITS = {"a", "an", "the", "my", "your", "some", "of", "to", "un", "une", "le",
           "la", "les", "des", "de", "du", "mon", "ma", "mes"}
_FIN_PH = re.compile(r"[.!?…]$")
PAUSE_PHRASE = 0.7                  # un blanc plus long finit la phrase


def _formules(decl):
    out = []
    for f in re.split(r"[,;|\n]+", str(decl or "")):
        mots = [_norme(w) for w in f.split()]
        mots = [w for w in mots if w and w not in _PETITS] or [w for w in mots if w]
        if mots:
            out.append(mots)
    return out


def _colle(dit, cible):
    """« packs » dit pour « pack » : oui ; « pa » pour « pack » : non."""
    return dit == cible or (len(cible) >= 3 and dit.startswith(cible) and len(dit) - len(cible) <= 3)


def declenchements(mots, decl):
    """[(depart, fin_de_phrase)] : chaque fois que `decl` est dit dans `mots`
    [(texte, debut, fin)]. Le depart est le PREMIER mot de la formule
    entendu dans la phrase (« rip », ou « pack » s'il vient avant)."""
    fs = _formules(decl)
    if not mots or not fs:
        return []
    # Les phrases : ponctuation de whisper, ou un blanc de plus de 0,7 s.
    phrases, cur = [], []
    for k, m in enumerate(mots):
        cur.append(m)
        suiv = mots[k + 1] if k + 1 < len(mots) else None
        if (_FIN_PH.search(str(m[0]).strip()) or suiv is None
                or float(suiv[1]) - float(m[2]) > PAUSE_PHRASE):
            phrases.append(cur)
            cur = []
    out = []
    for ph in phrases:
        plats = [_norme(m[0]) for m in ph]
        fin = float(ph[-1][2])
        for f in fs:
            if len(f) == 1:
                for k, w in enumerate(plats):
                    if _colle(w, f[0]):
                        out.append((float(ph[k][1]), fin))
                continue
            vus = [next((k for k, w in enumerate(plats) if _colle(w, c)), None) for c in f]
            if all(v is not None for v in vus):
                out.append((float(ph[min(vus)][1]), fin))
    # Deux formules qui tombent sur le meme mot ne font qu'un depart.
    out.sort()
    propre = []
    for a, b in out:
        if propre and a - propre[-1][0] < 0.3:
            continue
        propre.append((round(a, 3), round(b, 3)))
    return propre


def poser(calque, mots_nous, total, larg, haut, tete=None):
    """Ou et quand poser chaque element dans NOTRE video de `total` secondes.
    -> [{element, t0, t1, x, y, l, h}] en secondes et en pixels de sortie.

    `tete(t0, t1)` : la fraction de la hauteur ou arrive le haut de NOTRE
    tete entre ces deux instants de la video (ou None). Un element qui
    descendrait sur le visage est remonte, et rapetisse s'il n'y a pas la
    place — on ne cadre jamais comme la personne de l'exemple. Les
    elements arrives ENSEMBLE (un logo et son slogan) bougent ensemble,
    sinon ils se retrouvent l'un sur l'autre."""
    els = [e for e in (calque or {}).get("elements") or [] if not e.get("off")]
    if not els or total <= 0:
        return []
    f = carte_temps(calque.get("mots") or [], mots_nous, float(calque.get("duree") or 0.0), total)
    vw, vh = float(calque.get("larg") or 1), float(calque.get("haut") or 1)
    HAUT_SUR = 0.075                 # au-dessus, l'interface de TikTok/Reels
    # (Fonctionnalité ajoutée : un element a declencheur n'a plus de moment
    # fixe — il est pose plus bas, sur ce qui est dit.)
    decls = [e for e in els if str(e.get("declencheur") or "").strip()]
    els = [e for e in els if not str(e.get("declencheur") or "").strip()]
    out = []
    for e in sorted(els, key=lambda z: z["t0"]):
        d = float(e["t1"]) - float(e["t0"])
        t0 = f(e["t0"])
        # Un film garde SA vitesse (son animation est dedans) : plus court
        # que sa place, sa derniere image tient ; plus long, il est coupe.
        t1 = max(t0 + min(d, 0.6), min(f(e["t1"]), t0 + d + 1.5))
        t0, t1 = max(0.0, t0), min(total, t1)
        # Un element qui tient jusqu'a la fin de l'exemple tient jusqu'a la
        # fin de NOTRE video (30/11 : le dernier jeu de logos de CapCut
        # disparaissait 0,15 s avant la fin).
        if float(e["t1"]) >= float(calque.get("duree") or 0.0) - 0.5:
            t1 = total
        if t1 - t0 < 0.25:
            continue
        out.append({"element": e, "t0": round(t0, 3), "t1": round(t1, 3),
                    "b": [e["px"][0] / vw, e["px"][1] / vh, e["px"][2] / vw, e["px"][3] / vh]})
    # Les groupes : arrives a moins de 0,4 s l'un de l'autre dans l'exemple.
    groupes = []
    for p in out:
        if groupes and abs(float(p["element"]["t0"]) - float(groupes[-1][0]["element"]["t0"])) <= 0.4:
            groupes[-1].append(p)
        else:
            groupes.append([p])
    for g in groupes:
        gy0 = min(p["b"][1] for p in g)
        gy1 = max(p["b"][1] + p["b"][3] for p in g)
        gx0 = min(p["b"][0] for p in g)
        gx1 = max(p["b"][0] + p["b"][2] for p in g)
        k, dy = 1.0, 0.0
        th = None
        if tete is not None:
            try:
                th = tete(min(p["t0"] for p in g), max(p["t1"] for p in g)) if callable(tete) else float(tete)
            except Exception:                                   # noqa: BLE001
                th = None
        th_ex = calque.get("tete_ex")
        th_nous = getattr(tete, "mediane", None) if callable(tete) else th
        if th_ex is not None and th_nous is not None:
            # A LA PLACE QU'ILS AVAIENT PAR RAPPORT A LA TETE (30/11). Les
            # logos de CapCut flanquent le visage (VN a gauche, Premiere a
            # droite, a hauteur des yeux) : les remonter tous au-dessus du
            # crane les rapetissait de moitie. Le monteur de l'exemple les a
            # deja places pour ne pas cacher le visage ; on garde ce placement,
            # decale de l'ecart entre sa tete et la notre, a la meme taille.
            # Seule borne : jamais dans l'interface de TikTok en haut.
            dy = float(th_nous) - float(th_ex)
            if gy0 + dy < HAUT_SUR:
                dy = HAUT_SUR - gy0
            if gy1 + dy > 0.98:
                dy = 0.98 - gy1
        elif th is not None:
            # Jusqu'a 2 % sous le sommet du crane : des cheveux, pas le visage.
            bas = max(HAUT_SUR + 0.08, th + 0.02)
            if gy1 > bas:
                dispo = bas - HAUT_SUR
                if gy1 - gy0 > dispo:                      # pas la place : on rapetisse
                    k = dispo / (gy1 - gy0)
                dy = bas - (gy0 + (gy1 - gy0) * k)
        cx = (gx0 + gx1) / 2
        for p in g:
            x, y, l, h = p.pop("b")
            # L'echelle se fait autour du centre du groupe, en haut.
            x, y = cx + (x - cx) * k, gy0 + (y - gy0) * k + dy
            l, h = l * k, h * k
            p.update(x=int(round(x * larg)), y=int(round(y * haut)),
                     l=int(round(l * larg)) // 2 * 2, h=int(round(h * haut)) // 2 * 2)
    out = [p for p in out if p["l"] >= 8 and p["h"] >= 8]
    # Deux elements au meme endroit ne se recouvrent pas : le premier
    # s'efface quand le suivant arrive.
    for i, p in enumerate(out):
        for q in out[i + 1:]:
            croise = not (q["x"] >= p["x"] + p["l"] or p["x"] >= q["x"] + q["l"]
                          or q["y"] >= p["y"] + p["h"] or p["y"] >= q["y"] + q["h"])
            # (Arrives ENSEMBLE — un logo et son slogan — ils vont ensemble.)
            # (30/11) Ni deux elements que l'EXEMPLE montre en meme temps :
            # l'etiquette « Good » restait du debut a la fin, et le logo
            # suivant la coupait au premier changement.
            ensemble = float(p["element"]["t1"]) > float(q["element"]["t0"]) + 0.3
            if croise and not ensemble and p["t0"] + 0.3 < q["t0"] < p["t1"]:
                p["t1"] = max(p["t0"] + 0.2, q["t0"])
    # Fonctionnalité ajoutée : les elements DECLENCHES par ce qui est dit.
    # Place « tete » : comme une image par mot, au-dessus de NOTRE tete,
    # du mot a la fin de la phrase. Sinon : a la place et a la taille de
    # l'exemple, le film rejoue depuis son debut, une fois, a chaque fois.
    for e in decls:
        fois = declenchements(mots_nous, e.get("declencheur"))
        d = max(0.6, float(e["t1"]) - float(e["t0"]))
        for n, (t0, fin_ph) in enumerate(fois):
            if t0 >= total:
                continue
            suivant = fois[n + 1][0] if n + 1 < len(fois) else total
            if e.get("decl_place") == "tete":
                t1 = min(max(fin_ph, t0 + 0.6), suivant, total)
                th = None
                if tete is not None:
                    try:
                        th = tete(t0, t1) if callable(tete) else float(tete)
                    except Exception:                           # noqa: BLE001
                        th = None
                bas = (th if th is not None else 0.35) * haut - 12
                top = HAUT_SUR * haut
                dispo = bas - top
                if dispo < haut * 0.12:
                    dispo = max(60, bas - haut * 0.03)
                    top = bas - dispo
                ar = max(0.05, float(e["px"][2]) / max(1.0, float(e["px"][3])))
                l = min(larg * 0.72, dispo * ar)
                h = l / ar
                x, y = (larg - l) / 2, max(10, bas - h)
            else:
                t1 = min(t0 + d, suivant, total)
                x, y = e["px"][0] / vw * larg, e["px"][1] / vh * haut
                l, h = e["px"][2] / vw * larg, e["px"][3] / vh * haut
            if t1 - t0 < 0.25 or l < 8 or h < 8:
                continue
            out.append({"element": e, "t0": round(t0, 3), "t1": round(t1, 3),
                        "x": int(round(x)), "y": int(round(y)),
                        "l": int(round(l)) // 2 * 2, "h": int(round(h)) // 2 * 2,
                        "declenche": True})
    out.sort(key=lambda p: p["t0"])
    return out
