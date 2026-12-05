# fpv-uploader

Cet outil en ligne de commande pour Windows remplace l’audio des vidéos DVR FPV par des morceaux de `tracks/`.  
Il numérote les vols et publie les vidéos sur YouTube.  
Chaque nouvelle vidéo est ajoutée en tête de la playlist configurée, « Tiny Whoop Sessions » pour ce projet.

## Installation sous Windows

1. Installez uv et FFmpeg.

   ```powershell
   winget install --id astral-sh.uv -e
   winget install --id Gyan.FFmpeg -e
   ```

   uv installe automatiquement une version compatible de Python (3.12 ou plus) si nécessaire.
   Pour installer Python séparément, utilisez `winget install --id Python.Python.3.12 -e`.

2. Dans un nouveau terminal, vérifiez FFmpeg avec `ffmpeg -version`.
   Si FFmpeg ou ffprobe est absent du `PATH`, indiquez le chemin de son exécutable dans
   `ffmpeg_path` ou `ffprobe_path` dans la configuration créée à l’étape suivante.

3. Depuis la racine du dépôt, installez les dépendances et créez la configuration locale.

   ```powershell
   uv sync
   copy config.example.yaml config.yaml
   ```

## Utilisation

Placez les vidéos source dans `videos/` et les morceaux de la Bibliothèque audio YouTube dans `tracks/`.
Pour publier, renseignez `playlist_id` et configurez l’accès à YouTube.

Raccourcis : double-cliquez sur **`upload.cmd`** (la fenêtre reste ouverte à la fin), ou lancez `.\upload.ps1`
depuis PowerShell. Les deux exécutent `uv run fpv-uploader run` depuis le dossier du projet et acceptent les mêmes
options (`--dry-run`, `--unlisted`, `--state …`).

De même, **`import.cmd`** lance `fpv-uploader import` (options `--keep`, `--port`, `--sd`), et
**`import-upload.cmd`** enchaîne les deux : import du vol, message « you can unplug the drone », appui sur Entrée,
puis montage et upload (ses options, comme `--unlisted`, vont à l’upload). Si l’import échoue, rien n’est uploadé.

| Commande | Effet |
| --- | --- |
| `uv run fpv-uploader run --dry-run` | Produit les MOV dans `output/` et affiche le titre, la durée, les morceaux et la description, sans appeler YouTube, déplacer les sources ni écrire l’état. |
| `uv run fpv-uploader run` | Monte et publie les vidéos en mode public, puis les ajoute à la playlist. |
| `uv run fpv-uploader run --unlisted --state test_state.json` | Publie en mode non répertorié avec un fichier d’état distinct. Les sources traitées sont déplacées dans `done/`. |
| `uv run fpv-uploader import` | Importe un vol : télécharge la blackbox du drone branché en USB, copie la vidéo de la carte SD du DVR dans un nouveau dossier `videos/vol_…`, vérifie les copies, puis efface la vidéo de la carte et la flash du drone. `--keep` n’efface rien ; `--port COM4` et `--sd F:\` forcent la détection. |
| `uv run fpv-uploader tracks sync` | Ajoute les nouveaux morceaux à `tracks.yaml` et conserve les entrées existantes. |
| `uv run fpv-uploader auth` | Autorise ou renouvelle l’accès à YouTube si nécessaire et affiche la chaîne connectée. |
| `uv run fpv-uploader playlists` | Liste les playlists du compte avec leur identifiant, leur titre, leur visibilité et leur nombre de vidéos. |

## Fonctionnement

- **Sources.** Dans `videos/`, une vidéo seule est traitée telle quelle. Un dossier contenant **une** vidéo et des journaux blackbox (`.bbl`, `.bfl`) est un dossier de vol : la vidéo reçoit les panneaux de télémétrie. Un dossier sans journaux voit ses vidéos traitées normalement. Un dossier avec plusieurs vidéos et des journaux, ou des journaux sans vidéo, arrête tout avant le moindre traitement.
- **Dossier de vol.** Les journaux sont décodés (doublons comme `btfl_all.bbl` ignorés ; ils doivent venir d’une seule mise sous tension du drone). La vidéo est synchronisée automatiquement en comparant le mouvement de l’image au gyroscope : recherche de tous les décalages possibles (vidéo démarrée avant ou après le drone) et de la dérive d’horloge, puis vérification par fenêtres de 10 s. Une synchronisation ambiguë ou incohérente est une erreur : la vidéo n’est pas produite. Le montage est réencodé en H.264 1920×1080 (libx264, reproductible) : vidéo 4:3 au centre, sticks et courbes POWER/SIGNAL à gauche, drone 3D, rotation, facteur de charge et moteurs à droite. Les chapitres YouTube (un par vol d’au moins 10 s, au moins 3) sont ajoutés à la description, à la place de `{chapters}` ou à la fin. Après publication, tout le dossier passe dans `done/`.
- **Ordre.** Le tri naturel se fait sur les noms de fichiers, sans tenir compte de la casse ni des dates. Par exemple, `PICT2.AVI` passe avant `PICT10.AVI`.
- **Numérotation.** `start_index` initialise le compteur quand le fichier d’état est absent. Dès sa création au premier upload réussi, le fichier d’état fait foi. Un index est consommé uniquement après un upload réussi.
- **Bande-son.** `random` tire les morceaux au hasard en évitant les répétitions immédiates s’il y a plusieurs morceaux. `loop` suit l’ordre de `tracks.yaml` et reprend au morceau suivant grâce au curseur enregistré. Le montage applique un fondu enchaîné entre les morceaux et un fondu de sortie. FFmpeg copie le flux vidéo sans réencodage dans un MOV au format 4:3 par défaut, avec la nouvelle bande-son en AAC.
- **Playlist et fichiers traités.** La position `0` place la vidéo en tête si la playlist est en tri **Manuel**. Après l’ajout à la playlist, la source passe dans `done/` et le MOV de travail est supprimé. En cas de collision dans `done/`, le nom reçoit un suffixe comme ` (1)`.
- **Reprise après une interruption.** L’état identifie chaque source par son empreinte SHA-256 et enregistre l’identifiant YouTube dès le succès de l’upload. À la relance, l’outil reprend l’insertion dans la playlist si elle reste à faire, ou déplace simplement la source si l’insertion est déjà enregistrée. Une interruption après la réception du fichier par YouTube mais avant la réponse peut produire un doublon à la relance.
- **Fichiers ignorés par Git.** `config.yaml`, `client_secret*.json`, `token.json`, `state.json`, `*_state.json`, `videos/`, `tracks/`, `output/`, `done/`, `.venv/`, `__pycache__/`, `*.pyc`, `.pytest_cache/` et `pytest-cache-files-*/`.

## Configuration

Les chemins relatifs de `config.yaml` partent du dossier qui contient ce fichier.
Un chemin relatif fourni à `--state` part du dossier courant.

| Clé | Valeur dans `config.example.yaml` | Rôle |
| --- | --- | --- |
| `videos_dir` | `videos` | Dossier des vidéos source. |
| `video_extensions` | `[".avi"]` | Extensions traitées, sans distinction de casse. |
| `tracks_dir` | `tracks` | Dossier des fichiers audio. |
| `tracks_file` | `tracks.yaml` | Catalogue des morceaux et de leurs licences. |
| `output_dir` | `output` | Dossier des montages MOV. |
| `done_dir` | `done` | Dossier des sources traitées. |
| `state_file` | `state.json` | Fichier d’état, remplaçable avec `--state`. |
| `start_index` | `25` | Premier numéro si le fichier d’état est absent. |
| `title_template` | `"Air75II - Flight #{n}"` | Gabarit du titre avec `{n}` pour le numéro de vol. |
| `description_template` | `Music:` suivi de `{tracklist}` à la ligne | Gabarit de la description avec `{tracklist}` et, si souhaité, `{n}` et `{chapters}`. |
| `tracklist_line` | `"- {title} — {artist}"` | Gabarit d’une ligne de la liste des morceaux. |
| `chapters_heading` | `"Chapters:"` | Titre placé avant les chapitres (vide pour aucun). |
| `chapter_intro` | `"Intro"` | Chapitre de 0:00 quand le premier vol commence après 10 s. |
| `chapter_template` | `"Flight {k}"` | Titre d’un chapitre de vol, `{k}` étant son numéro. |
| `audio_mode` | `random` | Sélection aléatoire (`random`) ou en boucle (`loop`). |
| `crossfade_seconds` | `5` | Durée du fondu enchaîné en secondes. À `0`, les morceaux sont concaténés directement. |
| `fade_out_seconds` | `3` | Durée du fondu de sortie en secondes, plafonnée à la moitié de la vidéo. |
| `audio_bitrate` | `192k` | Débit de l’audio AAC. |
| `aspect` | `"4:3"` | Rapport d’image du MOV. |
| `playlist_id` | `null` | Identifiant de la playlist cible, obligatoire pour publier. |
| `category_id` | `"22"` | Identifiant de catégorie YouTube. |
| `notify_subscribers` | `true` | Demande à YouTube de notifier les abonnés. |
| `made_for_kids` | `false` | Indique si la vidéo est conçue pour les enfants. |
| `client_secret_file` | `client_secret.json` | Fichier des identifiants du client OAuth. |
| `token_file` | `token.json` | Fichier du jeton OAuth enregistré. |
| `ffmpeg_path` | `null` | Chemin de secours si `ffmpeg` est absent du `PATH`. |
| `ffprobe_path` | `null` | Chemin de secours si `ffprobe` est absent du `PATH`. |

## Configuration de l'API YouTube

Configuration faite une seule fois, dans la [Google Cloud Console](https://console.cloud.google.com) (écrans de novembre 2026).

1. **Projet et API.** Créez un projet sur <https://console.cloud.google.com/projectcreate> (avec un compte Gmail
   personnel, sans organisation : « No organization »). Activez **YouTube Data API v3** dans l'API Library
   (<https://console.cloud.google.com/apis/library>), puis vérifiez sa présence dans
   <https://console.cloud.google.com/apis/enabled>.
   - Un projet supprimé reste 30 jours « en attente de suppression » et compte toujours dans le quota de projets.
     Il peut être restauré depuis « Manage resources » › **Resources pending deletion** › **Restore**. Après une
     restauration, les services peuvent mettre un moment à refonctionner.
2. **Écran de consentement.** Ouvrez **Google Auth platform › Branding** (**Get Started**). Renseignez App name
   et User support email, choisissez l'audience **External** (Internal exige une organisation Workspace),
   indiquez une adresse de contact et acceptez la User Data Policy. Ensuite, dans **Audience** › **Test users**,
   ajoutez le compte Gmail de la chaîne. Le statut reste **Testing**.
   - Le mode **Personal** (aucune expiration, aucun écran « non validée ») n'est proposé que sur un nouveau projet
     créé par l'assistant Personal. Ce choix est définitif.
3. **Client OAuth.** Dans **Google Auth platform › Clients** › **Create Client**, choisissez le type **Desktop app**.
   **Téléchargez le JSON tout de suite** : le secret n'est téléchargeable qu'à la création (ensuite, utilisez
   **Add Secret**). Enregistrez-le à la racine du dépôt sous le nom `client_secret.json`. Ce fichier est ignoré par git.
4. **Première autorisation.** Lancez `uv run fpv-uploader auth`. Le navigateur s'ouvre : choisissez le compte de la
   chaîne et acceptez l'écran « application non validée » (c'est votre propre application). Le jeton est enregistré
   dans `token.json`, lui aussi ignoré par git.
5. **Playlist.** Lancez `uv run fpv-uploader playlists`, puis copiez l'ID de « Tiny Whoop Sessions » dans
   `playlist_id` de `config.yaml`. La playlist doit être en tri **Manuel** dans YouTube Studio.
6. **Mode Test.** L'application reste en mode Test : le refresh token expire 7 jours après chaque autorisation.
   L'outil le détecte, rouvre le navigateur pour réautoriser, puis continue.

## Dépannage

- **Jeton expiré.** Si le renouvellement échoue au démarrage, l’outil ouvre automatiquement le navigateur pour réautoriser l’accès. En mode OAuth « Test », le jeton de renouvellement expire après 7 jours. Si l’erreur survient pendant un upload, relancez la commande. [Documentation OAuth de Google](https://developers.google.com/identity/protocols/oauth2#expiration)
- **`manualSortRequired`.** Passez la playlist en tri **Manuel**, puis relancez le traitement avec le même fichier d’état.
- **Morceau sans entrée ou licence incorrecte.** Lancez `uv run fpv-uploader tracks sync` pour ajouter les entrées manquantes. Pour une entrée existante, vérifiez la provenance du morceau et corrigez `tracks.yaml` si sa licence est bien `youtube-audio-library`.
- **Quota YouTube.** Le quota par défaut est de 100 uploads par jour et par projet API. Attendez sa remise à zéro si vous l’avez atteint. [Quotas de l’API YouTube](https://developers.google.com/youtube/data/determine_quota_cost)
