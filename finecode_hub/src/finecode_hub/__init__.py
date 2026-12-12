"""The Hub: manage all workspaces of one product from outside every boundary."""

from importlib.metadata import version

__version__: str = version("finecode_hub")

__all__ = ["__version__"]
