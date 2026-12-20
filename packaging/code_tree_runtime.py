"""Bind all frozen pilot processes to the Code Tree binaries inside their own bundle."""

import os
from pathlib import Path
import sys


def configure_provider(root: Path) -> None:
    """Use the bundled pair even when the parent shell points to a different build."""
    directory = root / "ct-pilot"
    suffix = "dylib" if sys.platform == "darwin" else "so"
    binary = directory / "code-tree"
    library = directory / f"libcodetree.{suffix}"
    if not binary.is_file() or not library.is_file():
        raise RuntimeError("Missing bundled Code Tree executable or C API library")
    os.environ["ATLAS_GRAPH_PROVIDER"] = "code-tree"
    os.environ["ATLAS_CODE_TREE_BIN"] = str(binary)
    os.environ["ATLAS_CODE_TREE_LIB"] = str(library)


if getattr(sys, "frozen", False):
    configure_provider(Path(sys._MEIPASS))
