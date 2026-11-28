import argparse
import sys
import traceback
from pathlib import Path

from .config import load_config
from .errors import FpvError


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

    auth = commands.add_parser("auth", help="Autoriser l'accès à YouTube.")
    playlists = commands.add_parser("playlists", help="Lister les playlists YouTube.")
    for command in (run, sync, auth, playlists):
        command.add_argument("--config", type=Path, default=Path("config.yaml"), metavar="FICHIER")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 1

    try:
        load_config(args.config)
    except FpvError as exc:
        if args.debug:
            traceback.print_exc()
        else:
            print(str(exc), file=sys.stderr)
        return 1

    print("pas encore implémenté")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
