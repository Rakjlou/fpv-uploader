import argparse
import sys
import traceback
from pathlib import Path

from . import pipeline
from .config import load_config
from .console import progress
from .errors import FpvError
from .media import resolve_ffprobe
from .tracks import sync_tracks
from .youtube import connect


def _print_playlists(playlists: list[dict[str, str | int]]) -> None:
    rows = [("ID", "Titre", "Confidentialité", "Nombre de vidéos")]
    rows.extend(
        (str(item["id"]), str(item["title"]), str(item["privacyStatus"]), str(item.get("itemCount", "—")))
        for item in playlists
    )
    id_width, title_width, privacy_width, count_width = (max(map(len, col)) for col in zip(*rows))
    for playlist_id, title, privacy, count in rows:
        print(f"{playlist_id:<{id_width}}  {title:<{title_width}}  {privacy:<{privacy_width}}  {count:>{count_width}}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fpv-uploader")
    parser.add_argument("--debug", action="store_true", help="Afficher la trace complète en cas d'erreur.")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="Traiter les vidéos FPV.")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--unlisted", action="store_true")
    run.add_argument("--state", type=Path, metavar="FICHIER")

    tracks = commands.add_parser("tracks", help="Gérer le catalogue des morceaux.")
    track_commands = tracks.add_subparsers(dest="tracks_command", required=True)
    sync = track_commands.add_parser("sync", help="Ajouter les nouveaux morceaux au catalogue.")

    importer = commands.add_parser("import", help="Importer un vol : vidéo de la carte SD et blackbox du drone.")
    importer.add_argument("--keep", action="store_true", help="Ne rien effacer (carte SD et flash du drone).")
    importer.add_argument("--port", metavar="COM", help="Port série du drone (détecté sinon).")
    importer.add_argument("--sd", type=Path, metavar="LECTEUR", help="Racine de la carte SD (détectée sinon).")

    auth = commands.add_parser("auth", help="Autoriser l'accès à YouTube.")
    playlists = commands.add_parser("playlists", help="Lister les playlists YouTube.")
    for command in (run, importer, sync, auth, playlists):
        command.add_argument("--config", type=Path, default=Path("config.yaml"), metavar="FICHIER")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1

    try:
        cfg = load_config(args.config)
        if args.command == "run":
            return pipeline.run(cfg, dry_run=args.dry_run, unlisted=args.unlisted, state_path=args.state,
                                progress=progress)
        if args.command == "import":
            from .importer import run_import

            run_import(cfg, keep=args.keep, port=args.port, card=args.sd, progress=progress)
            return 0
        if args.command == "auth":
            print(f"Connecté à la chaîne : {connect(cfg).channel_title()}")
            return 0
        if args.command == "playlists":
            _print_playlists(connect(cfg).list_my_playlists())
            return 0

        added = sync_tracks(cfg, resolve_ffprobe(cfg))
        if not added:
            print("tracks.yaml est à jour")
        for track in added:
            note = " (artiste inconnu)" if track.artist == "Unknown" else ""
            print(f"{track.title} — {track.artist}{note}")
        return 0
    except FpvError as exc:
        if args.debug:
            traceback.print_exc()
        else:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
