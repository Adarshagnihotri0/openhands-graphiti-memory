"""Long-term project memory for OpenHands agents on a Graphiti knowledge graph."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("openhands-graphiti-memory")
except PackageNotFoundError:  # running from a source checkout without installing
    __version__ = "0.0.0"

__all__ = ["__version__"]
