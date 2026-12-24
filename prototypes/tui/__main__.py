"""Launch the standalone station mock without loading the CLI or its configuration."""

from argparse import ArgumentParser

from app import StationApp
from fake import SCENARIOS


if __name__ == "__main__":
    parser = ArgumentParser(description="Interactive FPV ground station mock")
    parser.add_argument("--scenario", choices=SCENARIOS, default="happy")
    StationApp(parser.parse_args().scenario).run()
