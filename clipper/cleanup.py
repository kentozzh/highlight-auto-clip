"""Remove job-owned media without following links or touching the delivery tree."""

import json
import logging
import re
import stat
from pathlib import Path

_LOG = logging.getLogger(__name__)
_ID = re.compile(r"[0-9a-f]{32}")
_SOURCE = re.compile(r"source(?:-[0-9]+)?\.mp4")
_WORK = re.compile(r"(?:merged|(?:[0-9]+-)?(?:highlight|prefixed)|previous-[0-9a-f]{32}|\.export-.+)\.mp4")
_TEMP = re.compile(r"tmp[a-z0-9_]{8}")


def _checked(path: Path):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError(f"Refusing linked job path: {path}")
    return info


def _remove_empty(path: Path) -> None:
    if not any(path.iterdir()):
        path.rmdir()


def _remove(path: Path, keep: set[Path], *, recursive: bool = False) -> None:
    if path in keep:
        return
    info = _checked(path)
    if stat.S_ISREG(info.st_mode):
        path.unlink()
    elif recursive and stat.S_ISDIR(info.st_mode):
        for child in list(path.iterdir()):
            _remove(child, keep, recursive=True)
        _remove_empty(path)


def clean_media(root: Path, batch_id: str, jobs: set[str], exports: list[str]) -> bool:
    """An empty job set denotes an interrupted upload, before queue insertion."""
    if not _ID.fullmatch(batch_id) or not all(_ID.fullmatch(job) for job in jobs):
        raise ValueError("Invalid job directory")
    batch = root / batch_id
    try:
        _checked(batch)
    except FileNotFoundError:
        return True
    keep = set()
    for payload in exports:
        output = json.loads(payload)
        if output.get("state") == "ready":
            keep.add(Path(output["path"]))
    complete = True

    def discard(path, *, recursive=False):
        nonlocal complete
        try:
            _remove(path, keep, recursive=recursive)
        except OSError:
            _LOG.exception("Could not clean %s", path)
            complete = False

    for folder in list(batch.iterdir()):
        if not _ID.fullmatch(folder.name) or (jobs and folder.name not in jobs):
            continue
        try:
            _checked(folder)
            for source in list(folder.iterdir()):
                if _SOURCE.fullmatch(source.name):
                    discard(source)
            work = folder / "work"
            try:
                _checked(work)
            except FileNotFoundError:
                pass
            else:
                for path in list(work.iterdir()):
                    if _WORK.fullmatch(path.name):
                        discard(path)
                    elif _TEMP.fullmatch(path.name) and stat.S_ISDIR(_checked(path).st_mode):
                        discard(path, recursive=True)
                _remove_empty(work)
            _remove_empty(folder)
        except OSError:
            _LOG.exception("Could not finish media cleanup for %s", folder)
            complete = False
    _remove_empty(batch)
    return complete
