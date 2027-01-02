"""How much room the store takes: its folder, and the file it had before Persist 64, which is empty once it has moved."""

import os
from pathlib import Path
from typing import Optional, Union


def store_folder(file: Union[str, Path]) -> Path:
    """Where Persist 64 keeps the store that is named by this file."""
    return Path(f"{file}.ceg")


def folder_size(folder: Path) -> int:
    total = 0
    for where, _, names in os.walk(folder):
        for name in names:
            try:
                total += os.lstat(os.path.join(where, name)).st_size
            except OSError:  # gone between the two: the store tidies up as it runs
                continue
    return total


def store_size(file: Optional[Union[str, Path]]) -> int:
    """Bytes on the disk; 0 where there is no store yet."""
    if file is None:
        return 0
    total = folder_size(store_folder(file))
    for part in (Path(file), Path(f"{file}-wal")):
        try:
            total += part.stat().st_size
        except OSError:
            continue
    return total


__all__ = ["folder_size", "store_folder", "store_size"]
