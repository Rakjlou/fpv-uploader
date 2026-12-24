"""Public entry point for the ground station."""

__all__ = ["FpvUploaderApp"]


def __getattr__(name):
    # Importing the station alone must work without loading Textual.
    if name == "FpvUploaderApp":
        from .app import FpvUploaderApp
        return FpvUploaderApp
    raise AttributeError(name)
