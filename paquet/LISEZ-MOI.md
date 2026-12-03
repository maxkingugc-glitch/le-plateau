# Le plateau — installation Linux (Wine, bac à sable, réseau filtré)

- `le-plateau.sh` : lanceur (→ `~/.local/bin/le-plateau`). Démarre l'app sous Wine dans
  bubblewrap **sans carte réseau** (`--unshare-net`), le vrai `$HOME` masqué.
- `proxy.py` + `reseau-bloques.txt` : **seule porte de sortie**. Tourne hors du bac à sable. Tout
  Internet est permis (ports 80/443) SAUF les serveurs du créateur (liste noire) et le réseau
  local. Ajouts perso : `~/.local/share/le-plateau/reseau-bloques.txt` ; refus notés dans
  `~/.local/share/le-plateau/reseau-refuses.log`.
- `pont.py` : ponts par sockets Unix (navigateur → app, téléphone sur le wifi → app, app → proxy).
- `clauderelais.py` + `app/claude_shim.py` : Wine ne sait pas lancer le programme Linux `claude` ;
  l'app passe par ce relais. Claude Code utilise un dossier de config propre et seulement
  `~/.claude/.credentials.json`.
- `app/reseau.py` : ceinture de sécurité dans le code (connexions directes hors boucle locale refusées).
- Retirés volontairement : le code d'accès (`garde.py`, serveur `plateau-acces.vercel.app`) et les
  mises à jour automatiques (site `tilionaas.github.io`).

## Outils ajoutés (v0.22)
- **Page Outils** (`/outils`, lien en bas à gauche du plateau) : revenus, validation, doublons,
  variantes, voix. Code : `app/outils.py`, `app/web/outils.html`.
- **Validation avant publication** : réglage dans Outils. Quand il est allumé, `publier()` met la
  vidéo en attente ; on valide sur la page Outils ou sur le téléphone (bloc « À valider »).
- **Revenus** : vidéos « Posté » × tarif par vidéo du deal. Un deal au CPM est compté « variable ».
- **Doublons** : empreinte visuelle (1 image/s) ; vidéos d'un même compte qui se ressemblent.
- **Variantes** : copies avec métadonnées retirées et variations d'encodage minimes (« Nettoyer » =
  métadonnées seulement). À réserver à tes comptes et à ce que les plateformes/clients permettent.
- **Voix** : micro -> whisper local -> « monte cinq variantes de la série X », avec confirmation.
  Aucun son ne quitte la machine.
- `sauvegarde.py` : sauvegarde chiffrée (gpg AES-256 + zstd) chaque nuit à 3 h 30 (systemd --user),
  copie cohérente de la base, 14 jours + 8 semaines gardés. Clé : `~/.config/le-plateau/sauvegarde.key`
  (À COPIER AILLEURS). `sauvegarde.py liste`, `sauvegarde.py restaurer FICHIER`.
- `maj-diff.py` : mises à jour par comparaison (aucun appel de l'app) ; signale les nouvelles
  adresses Internet et appels réseau/système ; `--appliquer` fusionne à trois.
- `installer.sh` : déploie le dépôt, installe le minuteur, relance. Augmenter `app/VERSION` à chaque
  changement de code, sinon le lanceur ne remplace pas le code actif.

## Version Windows (v0.23)
- `windows/construire.sh` compile `windows/sortie/Le-plateau-Setup-<version>.exe` (NSIS, sans
  administrateur, installe dans `%LOCALAPPDATA%\Programs\Le plateau`, raccourcis menu Démarrer + bureau).
  Les outils Windows (`python/`, `bin/` : Python embarqué, ffmpeg, whisper, yt-dlp) sont repris de
  `~/.local/opt/le-plateau` : ils ne sont pas dans le dépôt.
- Sur Windows il n'y a pas de bac à sable : `reseau.py` passe en mode direct (tout est permis sauf les
  serveurs du créateur, `reseau-bloques.txt`). Données dans `%USERPROFILE%\Le plateau` (jamais touchées
  par l'installateur ni le désinstalleur).
- Claude Code (monteur IA) est à installer sur le PC (claude.com/claude-code) ; whisper : le modèle se
  télécharge depuis l'app.
