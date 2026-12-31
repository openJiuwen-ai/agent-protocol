"""Read and discover files explicitly shared with an OPA requester."""

import os
from pathlib import Path, PureWindowsPath


def _shared_path(roots, root, relative_path):
    if not isinstance(root, str) or root not in roots or not isinstance(relative_path, str):
        raise ValueError("Unknown shared directory or invalid path")
    relative = Path(relative_path)
    windows = PureWindowsPath(relative_path)
    if not relative_path or relative.is_absolute() or windows.anchor or ".." in windows.parts or any(
        ":" in part for part in windows.parts
    ):
        raise ValueError("Expected a relative file path")
    base = Path(roots[root]).resolve(strict=True)
    target = (base / relative).resolve(strict=True)
    if not target.is_relative_to(base):
        raise ValueError("Path is outside the shared directory")
    return base, target


def read_shared_file(roots, root, relative_path):
    _, target = _shared_path(roots, root, relative_path)
    if not target.is_file():
        raise ValueError("File is outside the shared directory or is not a regular file")
    with target.open("rb") as stream:
        data = stream.read(7501)
    if not data or len(data) > 7500:
        raise ValueError("Expected a nonempty text file of at most 7500 bytes")
    content = data.decode("utf-8-sig")
    if not content.strip() or "\x00" in content:
        raise ValueError("Expected a nonempty UTF-8 text file")
    return content


def discover_shared_files(roots, root, relative_path=".", *, name=None):
    """List one directory or search for a literal filename substring."""
    if name is not None and (not isinstance(name, str) or not name.strip() or len(name) > 255):
        raise ValueError("Expected a filename substring of at most 255 characters")
    base, directory = _shared_path(roots, root, relative_path)
    if not directory.is_dir():
        raise ValueError("Expected a shared directory")
    pending = [directory]
    entries = []
    scanned = 0
    while pending:
        with os.scandir(pending.pop()) as children:
            for child in children:
                scanned += 1
                if scanned > 2000 or len(entries) >= 50:
                    return {"entries": entries, "truncated": True}
                path = Path(child.path)
                if child.is_symlink() or path.resolve().parent != path.parent:
                    continue
                is_dir = child.is_dir(follow_symlinks=False)
                if name is not None and is_dir:
                    pending.append(path)
                elif (is_dir or child.is_file(follow_symlinks=False)) and (
                    name is None or name.casefold() in child.name.casefold()
                ):
                    entries.append({"path": path.relative_to(base).as_posix(),
                                    "type": "directory" if is_dir else "file"})
    return {"entries": entries, "truncated": False}
