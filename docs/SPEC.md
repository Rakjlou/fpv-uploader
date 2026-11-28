# fpv-uploader — spécification technique

Outil CLI Windows qui remplace l'audio des vidéos DVR FPV par de la musique de `tracks/`,
les uploade sur YouTube, les numérote et les place en tête de la playlist « Tiny Whoop Sessions ».

Toutes les API et options citées ici ont été vérifiées (doc officielle, ou `ffmpeg -h` / introspection
des paquets installés) le 2026-11-28. Ne pas en utiliser d'autres sans les vérifier.

---

## 1. Faits établis en phase 1 (médias réels)

- Sources : `PICT00xx.AVI`, AVI, vidéo **MJPEG 720×576 yuvj422p, 30 fps nominal**, audio ADPCM IMA mono 16 160 Hz
  (supprimé). Aucun SAR stocké.
- Le DVR **perd des images** (~15 % des index sont vides). Les timestamps restent justes : le remux en copie
  les conserve et la durée est exacte. Ne jamais « corriger » le framerate.
- Sortie : **MOV** (MJPEG copié, tag `jpeg`, + AAC). Testé : nombre de paquets et durée identiques à la source.
- L'image est en **4:3** → `-aspect 4:3` (avec la copie de flux, le rapport est écrit au niveau du conteneur ;
  vérifié : SAR 16:15, DAR 4:3 en sortie).
- Les MP3 de `tracks/` n'ont aucun tag ID3 → titre/artiste tirés du nom `Titre - Artiste.mp3`.

## 2. Stack et structure

- Python ≥ 3.12, projet géré avec **uv** (`pyproject.toml`, backend `hatchling`, layout `src/`).
- Dépendances : `google-api-python-client>=2.202`, `google-auth-oauthlib>=1.5`, `google-auth>=2.63`, `pyyaml`.
  Dev : `pytest`.
- Point d'entrée : `[project.scripts] fpv-uploader = "fpv_uploader.cli:main"` → `uv run fpv-uploader ...`.
- CLI avec `argparse` (pas de dépendance CLI supplémentaire).

```
pyproject.toml
config.example.yaml        # versionné ; config.yaml (local) est créé à partir de lui
tracks.yaml                # versionné
src/fpv_uploader/
  cli.py        # argparse, sous-commandes, codes de sortie
  config.py     # chargement/validation de config.yaml -> dataclass Config
  media.py      # résolution ffmpeg/ffprobe, probe(), natural_key()
  tracks.py     # lecture/validation/sync de tracks.yaml
  soundtrack.py # choix des morceaux (random/loop) — fonctions pures, RNG injectable
  render.py     # construction de la commande ffmpeg, rendu, contrôle du résultat
  state.py      # fichier d'état JSON, écriture atomique
  youtube.py    # OAuth, videos.insert résumable, playlistItems.insert, playlists.list
  pipeline.py   # orchestration de `run`
tests/
```

Pas de plugins, pas de base de données, pas de classes abstraites « pour plus tard ».

## 3. Configuration (`config.yaml`, chemins relatifs au dossier de la config)

```yaml
videos_dir: videos
video_extensions: [".avi"]       # comparaison insensible à la casse
tracks_dir: tracks
tracks_file: tracks.yaml
output_dir: output               # fichiers montés
done_dir: done                   # sources traitées
state_file: state.json           # surchargé par --state

start_index: 25                  # lu UNIQUEMENT si le fichier d'état n'existe pas
title_template: "Air75II - Flight #{n}"
description_template: |
  Musique :
  {tracklist}
tracklist_line: "- {title} — {artist}"

audio_mode: random               # random | loop
crossfade_seconds: 5             # fondu enchaîné entre deux morceaux (0 = concat simple)
fade_out_seconds: 3
audio_bitrate: 192k
aspect: "4:3"

playlist_id: null                # renseigné en phase 4
category_id: "22"
notify_subscribers: true
made_for_kids: false

client_secret_file: client_secret.json
token_file: token.json

ffmpeg_path: null                # utilisé seulement si ffmpeg n'est pas dans le PATH
ffprobe_path: null
```

- Gabarits : `str.format` avec uniquement les clés documentées (`{n}` pour le titre ; `{tracklist}`, `{n}`
  pour la description). Clé inconnue → erreur claire au démarrage.
- Contraintes YouTube (doc `videos` resource) : titre ≤ 100 caractères, description ≤ 5000 **octets**,
  ni `<` ni `>` dans les deux. Violation → erreur avant tout traitement (pas de troncature silencieuse).
- `ffmpeg`/`ffprobe` : `shutil.which()` d'abord, sinon `*_path` de la config, sinon erreur explicite
  (« installez ffmpeg : winget install ... »).
- Tous les `subprocess.run` en **liste d'arguments**, jamais `shell=True`, `ffmpeg -nostdin -hide_banner`.

## 4. `tracks.yaml` et commande `tracks sync`

Format (déjà généré) :
```yaml
tracks:
  - file: "Akatsuki Rising - The Mini Vandals.mp3"
    title: "Akatsuki Rising"
    artist: "The Mini Vandals"
    duration: 129.07
    license: youtube-audio-library
```

Validation, au début de `run` (y compris `--dry-run`) :
- chaque fichier audio de `tracks_dir` (`.mp3 .m4a .wav .flac .ogg`) a une entrée → sinon **erreur**
  listant les fichiers manquants et suggérant `fpv-uploader tracks sync` ;
- chaque entrée a `license: youtube-audio-library` → sinon **erreur** listant les entrées fautives ;
- entrée dont le fichier n'existe plus → **avertissement**, entrée ignorée pour la sélection ;
- `title`, `artist` non vides, `duration` > 0 ; au moins un morceau utilisable.

`fpv-uploader tracks sync` :
- ajoute une entrée pour chaque nouveau fichier : titre/artiste depuis les tags (`ffprobe -show_entries
  format_tags=title,artist -of json`), sinon depuis le nom `Titre - Artiste` (split sur la première
  occurrence de ` - ` ; sans séparateur : titre = nom, artiste = `"Unknown"`) ; durée via ffprobe ;
  `license: youtube-audio-library` (le dossier ne contient que des morceaux de la Bibliothèque audio) ;
- ne modifie jamais une entrée existante, ne supprime rien ; écrit les entrées triées par nom de fichier
  (yaml `sort_keys=False, allow_unicode=True`), écriture atomique ;
- affiche les entrées ajoutées et signale celles dont l'artiste est `Unknown`.

## 5. Fichier d'état (JSON)

```json
{
  "version": 1,
  "next_index": 25,
  "audio_cursor": 0,
  "videos": {
    "<sha256 du fichier source>": {
      "source": "PICT0048.AVI",
      "index": 25,
      "title": "Air75II - Flight #25",
      "youtube_id": "abc123",
      "playlist_item_id": "PLI...",
      "tracks": ["Nebula - The Grey Room _ Density & Time.mp3", "..."],
      "uploaded_at": "2026-11-28T17:00:00+01:00"
    }
  }
}
```

- Absent → créé en mémoire avec `next_index = start_index`, `audio_cursor = 0`. Il n'est écrit sur disque
  qu'au premier upload réussi. Ensuite `start_index` est ignoré.
- Écriture atomique : `tempfile.NamedTemporaryFile(dir=même dossier, delete=False)`, `flush` + `os.fsync`,
  puis `os.replace`.
- Hash : SHA-256 en lecture par blocs de 1 Mio.
- `--dry-run` **n'écrit jamais** l'état.

## 6. Bande-son

Entrées : durée `D` de la vidéo (= `format.duration` de ffprobe sur la source), morceaux utilisables
(ordre de `tracks.yaml`), mode, et pour `loop` le curseur.

- Avec `C = crossfade_seconds`, la durée utile de N morceaux vaut `somme(durées) − (N−1)·C`. On ajoute
  des morceaux jusqu'à ce que cette durée utile soit ≥ `D + 1 s`. Un morceau plus court que `2·C` → erreur
  de validation au démarrage, pour que le fondu reste possible.
- `random` : `rng.choice` parmi les morceaux différents du précédent (s'il n'y a qu'un morceau, on autorise
  la répétition). `rng` est injectable (`random.Random(seed)` dans les tests).
- `loop` : on part de `audio_cursor % len(morceaux)` en round-robin ; nouveau curseur = indice suivant le
  dernier morceau utilisé. Le curseur n'est sauvegardé dans l'état qu'avec un upload réussi.
- Pendant un `--dry-run` sur plusieurs vidéos, index et curseur progressent **en mémoire** pour afficher
  #25, #26, #27…

Commande ffmpeg (testée sur la vidéo réelle PICT0051, crossfade 5 s : plus aucun silence entre les morceaux) :
```
ffmpeg -nostdin -hide_banner -y
  -i <source.avi> -i <morceau1> -i <morceau2> -i <morceau3> ...
  -filter_complex "[1:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a1];
                   [2:a]aformat=...[a2]; [3:a]aformat=...[a3]; ...;
                   [a1][a2]acrossfade=d=<C>:c1=tri:c2=tri[x1];
                   [x1][a3]acrossfade=d=<C>:c1=tri:c2=tri[x2]; ...;
                   [x<N-1>]atrim=duration=<D>,afade=t=out:st=<D-F>:d=<F>[aout]"
  -map 0:v:0 -map "[aout]"
  -c:v copy -c:a aac -b:a <audio_bitrate> -aspect <aspect> -movflags +faststart
  -t <D> -f mov <output_dir>/<stem>.mov.part
```
- Le `.part` est renommé en `.mov` (`os.replace`) seulement si ffmpeg réussit ; sinon il est supprimé et
  l'erreur ffmpeg (stderr) est affichée.
- Cas particuliers : un seul morceau → `[a1]atrim=...` directement ; `C = 0` →
  `[a1][a2]...concat=n=<N>:v=0:a=1` à la place des `acrossfade` (options vérifiées via `ffmpeg -h filter=acrossfade`
  et `-h filter=concat`).
- `F = min(fade_out_seconds, D/2)`.
- Contrôle après rendu (ffprobe) : exactement 1 flux vidéo `mjpeg` et 1 flux audio `aac` ; |durée audio − D| < 0,1 s ;
  nombre de paquets vidéo identique à celui de la source (`-count_packets`). Si un contrôle échoue → erreur, pas d'upload.
- Nom du fichier monté : `<output_dir>/<stem>.mov` (ex. `PICT0048.mov`).

## 7. YouTube (`youtube.py`)

Versions vérifiées : google-api-python-client 2.202.0, google-auth-oauthlib 1.5.0, google-auth 2.63.1.

- Scope unique : `https://www.googleapis.com/auth/youtube`. Il est accepté par `videos.insert`,
  `playlistItems.insert` et `playlists.list`. `youtube.upload` seul ne suffit pas pour la playlist.
- Auth :
  - `Credentials.from_authorized_user_file(token_file, SCOPES)` si `token.json` existe ;
  - expiré + refresh token → `creds.refresh(google.auth.transport.requests.Request())`, puis réécriture
    atomique de `token.json` ;
  - sinon `InstalledAppFlow.from_client_secrets_file(client_secret_file, SCOPES)
    .run_local_server(port=0, access_type="offline", prompt="consent")` (les kwargs sont transmis à
    `authorization_url`), puis `token.json` = `creds.to_json()` ;
  - **Expiration gérée proprement** (en mode « Test », le refresh token expire au bout de 7 jours ; on accepte
    de se reconnecter chaque semaine) : si `creds.refresh()` lève `google.auth.exceptions.RefreshError`
    (ex. `invalid_grant`), ou si `token.json` est illisible ou n'a pas le bon scope, on affiche
    « Autorisation YouTube expirée ou révoquée, réautorisation dans le navigateur… », on relance
    `run_local_server` et on réécrit `token.json`, puis le traitement continue sans relancer la commande.
    Dans `run`, l'auth est faite **avant** le premier rendu, pour ne pas bloquer au milieu d'un lot.
    Si une `RefreshError` survient quand même pendant un upload : arrêt propre (code 1) avec ce même message
    et la consigne de relancer. L'état reste cohérent grâce à la reprise.
  - `client_secret.json` absent → message renvoyant à la section API du README.
  - `build("youtube", "v3", credentials=creds)`.
- Upload : `youtube.videos().insert(part="snippet,status", notifySubscribers=<cfg>, body={snippet: {title,
  description, categoryId}, status: {privacyStatus, selfDeclaredMadeForKids}}, media_body=MediaFileUpload(path,
  mimetype="video/quicktime", chunksize=8*1024*1024, resumable=True))`.
  - Boucle `status, response = request.next_chunk()` avec affichage de la progression.
  - Reprises selon le guide officiel `upload_video.py` : `HttpError` avec status 500/502/503/504 et exceptions
    réseau (`httplib2.HttpLib2Error`, `OSError`, `http.client.HTTPException`) → nouvel essai avec backoff
    `random.random() * 2**essai` s (max 10 essais) ; toute autre `HttpError` est remontée telle quelle.
  - Succès = la réponse contient `id`.
- Playlist : `youtube.playlistItems().insert(part="snippet", body={snippet: {playlistId, position: 0,
  resourceId: {kind: "youtube#video", videoId}}})`. Erreur `manualSortRequired` → message : « passez la
  playlist en tri Manuel ».
- Liste des playlists : `youtube.playlists().list(part="snippet,status", mine=True, maxResults=50, pageToken=...)`
  jusqu'à épuisement de `nextPageToken`.
- Quotas (doc) : `videos.insert` = 1 unité dans le bucket « Video Uploads » (100 par jour),
  `playlistItems.insert` = 50, `playlists.list` = 1, sur 10 000 par jour par défaut.
- Note doc : depuis le 2026-11-02, les vidéos uploadées par un projet API non audité ne sont plus forcées en privé
  (fin de la règle du 28/07/2020). Public et non répertorié fonctionnent donc sans audit.

## 8. CLI

```
fpv-uploader run [--dry-run] [--unlisted] [--state FICHIER] [--config config.yaml]
fpv-uploader tracks sync [--config ...]
fpv-uploader auth [--config ...]        # phase 4 : lance/rafraîchit l'OAuth, affiche la chaîne connectée
fpv-uploader playlists [--config ...]   # phase 4 : liste id / titre / confidentialité de mes playlists
```
- `privacyStatus` = `unlisted` si `--unlisted`, sinon `public`.
- Code de sortie : 0 = OK, 1 = erreur (message lisible, sans traceback, sauf avec `--debug`).

## 9. Déroulé de `run`

1. Charger la config, résoudre ffmpeg/ffprobe, valider `tracks.yaml`, charger l'état.
2. Hors `--dry-run` : vérifier que `playlist_id` est renseigné et que l'auth est possible, **avant** tout rendu.
3. Lister `videos_dir` (extensions configurées), tri par **clé naturelle** sur le nom (`re.split(r"(\d+)")`,
   chiffres → int, texte → casefold). Jamais les dates de fichiers.
4. Pour chaque vidéo, dans l'ordre :
   a. hash SHA-256 ;
   b. si le hash est dans l'état :
      - avec `playlist_item_id` → déjà faite : seulement la déplacer dans `done/` si elle est encore dans
        `videos/`, puis passer à la suivante ;
      - avec `youtube_id` mais sans `playlist_item_id` (crash entre les deux) → seulement l'insertion
        playlist, puis sauvegarde, puis `done/` ;
   c. sinon : index = `next_index`, titre, choix des morceaux, description, rendu ffmpeg ;
   d. `--dry-run` : afficher fichier source, durée, titre, morceaux, description, chemin du `.mov` ; ne rien
      uploader, ne rien déplacer, ne pas écrire l'état ; passer à la suivante ;
   e. upload. En cas d'échec → arrêt du lot (code 1), aucun index consommé ;
   f. **juste après le succès** : enregistrer l'entrée (`youtube_id`, index, titre, morceaux), `next_index += 1`,
      `audio_cursor` mis à jour → écriture atomique ;
   g. insertion en position 0 dans la playlist → `playlist_item_id` → écriture atomique ;
   h. déplacer la source dans `done/` (`shutil.move` ; si le nom existe déjà, suffixe ` (1)`, ` (2)`…),
      supprimer le `.mov` monté.
5. Résumé : vidéos uploadées (titre + `https://youtu.be/<id>`), vidéos ignorées.

Limite assumée : si le processus meurt pendant l'upload, après que YouTube a reçu le fichier mais avant la
réponse, la vidéo sera réuploadée à la relance (doublon à supprimer à la main). Pas de persistance des sessions
d'upload entre deux exécutions.

## 10. Fichiers ignorés par git

`client_secret*.json`, `token.json`, `state.json`, `*_state.json`, `config.yaml`, `output/`, `done/`,
`videos/`, `tracks/` (médias volumineux), `.venv/`, `__pycache__/`, `.pytest_cache/`.

## 11. Tests (pytest)

- Médias générés par ffmpeg dans `tmp_path` (fixtures de session) :
  - vidéo : `-f lavfi -i testsrc=size=720x576:rate=30 -f lavfi -i sine=frequency=440 -t 40 -c:v mjpeg
    -c:a adpcm_ima_wav out.avi` (même forme que le DVR), durée 40 s ;
  - morceaux : `sine` de 15 s, 12 s et 20 s à des fréquences différentes, en MP3 (44,1 kHz, comme les vrais),
    pour forcer l'enchaînement de plusieurs morceaux avec crossfade de 5 s sur une vidéo de 40 s.
- Couverture minimale :
  - `natural_key` : `PICT2` avant `PICT10`, insensible à la casse ;
  - sélection `random` : couvre `D+1` en tenant compte du crossfade, jamais deux fois le même morceau de suite (sur 200 seeds), cas d'un seul morceau ;
  - sélection `loop` : round-robin et curseur sur plusieurs vidéos ;
  - validation de `tracks.yaml` : entrée manquante, mauvaise licence, fichier orphelin ; `tracks sync` ajoute
    sans toucher aux entrées existantes ;
  - état : écriture atomique (pas de `.tmp` résiduel), `start_index` lu seulement en l'absence de fichier ;
  - rendu (intégration ffmpeg réel) : codec vidéo `mjpeg` copié (même nombre de paquets), audio AAC 48 kHz stéréo,
    durée = D ± 0,1 s, DAR 4:3, pas de silence > 0,5 s avant le fade (`silencedetect`) ;
  - pipeline avec YouTube **mocké** (objet factice injecté, aucun appel réseau) :
    - 3 vidéos → titres #25/#26/#27, insertions en position 0, sources dans `done/` ;
    - relance → zéro upload ;
    - échec d'upload → index non consommé ;
    - crash simulé après l'upload mais avant la playlist → la relance ne fait que l'insertion ;
    - `--dry-run` → pas d'état écrit, pas d'appel API, `.mov` présents ;
    - `--unlisted` → `privacyStatus: unlisted` ;
    - `--state` → fichier alternatif ;
  - auth (flow et `Credentials` mockés) : token valide → pas de flow ; `RefreshError` → flow relancé et
    `token.json` réécrit ; token absent → flow ;
  - gabarits : clé inconnue, titre > 100 caractères, `<` interdit.

## 12. Découpage en tâches (déléguées à Codex, relues et testées une par une)

| # | Tâche | Contenu | Validation |
|---|---|---|---|
| T1 | Squelette | `pyproject.toml` uv, package, `config.py`, `config.example.yaml`, `media.py` (which/config, probe, natural_key), `.gitignore`, CLI vide avec sous-commandes | `uv run pytest`, `uv run fpv-uploader --help` |
| T2 | Morceaux | `tracks.py` (chargement, validation, sync) + `tracks sync` | tests + `tracks sync` sur le vrai `tracks/` : aucun changement |
| T3 | Bande-son + état | `soundtrack.py`, `state.py` | tests unitaires |
| T4 | Rendu | `render.py` + fixtures médias | tests d'intégration + rendu de `PICT0051` relu à la main |
| T5 | YouTube | `youtube.py`, commandes `auth` et `playlists` | tests mockés (le réel attend la phase 4) |
| T6 | Pipeline | `pipeline.py`, `run` complet (dry-run, unlisted, state, reprise, done/) | suite complète |
| T7 | README | installation Windows (winget Python/uv/ffmpeg), usage, configuration API (complétée après la phase 4) | relecture |

Après T6 : `uv run fpv-uploader run --dry-run` sur le vrai `videos/` (phase 3).
