# Le plateau — installation Linux (Wine, bac à sable, réseau filtré)

- `le-plateau.sh` : lanceur (→ `~/.local/bin/le-plateau`). Démarre l'app sous Wine dans
  bubblewrap **sans carte réseau** (`--unshare-net`), le vrai `$HOME` masqué.
- `proxy.py` + `reseau-autorises.txt` : **seule porte de sortie**. Tourne hors du bac à sable,
  n'accepte que les sites de la liste (Anthropic, Buffer, Cloudflare R2, Meta, Notion, Reddit,
  Discord, Wikipédia, Hugging Face, TikTok/Instagram/YouTube pour yt-dlp). Refuse les adresses
  privées. Ajouts : `~/.local/share/le-plateau/reseau-autorises.txt` ; refus notés dans
  `~/.local/share/le-plateau/reseau-refuses.log`.
- `pont.py` : ponts par sockets Unix (navigateur → app, téléphone sur le wifi → app, app → proxy).
- `clauderelais.py` + `app/claude_shim.py` : Wine ne sait pas lancer le programme Linux `claude` ;
  l'app passe par ce relais. Claude Code utilise un dossier de config propre et seulement
  `~/.claude/.credentials.json`.
- `app/reseau.py` : ceinture de sécurité dans le code (connexions directes hors boucle locale refusées).
- Retirés volontairement : le code d'accès (`garde.py`, serveur `plateau-acces.vercel.app`) et les
  mises à jour automatiques (site `tilionaas.github.io`).
