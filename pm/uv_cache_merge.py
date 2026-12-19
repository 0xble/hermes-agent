"""Seeding the uv cache from a payload: the full and sdist-only merges and the per-entry copy, link and tree helpers they share. Split out of packages, which re-imports every name."""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import tempfile
import uuid


def _copy_seed_file(src: str | os.PathLike, dst: str | os.PathLike) -> str | os.PathLike:
    """Copy one payload cache file unless an earlier seed already copied it whole.

    A copy cut short leaves the file in place with too few bytes, so a matching
    size is what counts as done; a finished file is not rewritten.
    """
    try:
        if os.stat(dst).st_size == os.stat(src).st_size:
            return dst
    except FileNotFoundError:
        pass
    # Other profiles share this cache: publish only a complete copy, without
    # truncating the live entry or leaving a failed copy visible to readers.
    fd, staging = tempfile.mkstemp(prefix=".seed-", dir=Path(dst).parent)
    os.close(fd)
    try:
        shutil.copy2(src, staging)
        os.replace(staging, dst)
    finally:
        Path(staging).unlink(missing_ok=True)
    return dst


def _copy_seed_link(src: str | os.PathLike, dst: str | os.PathLike) -> None:
    """Recreate one payload cache symlink, healing a directory left by an older seed.

    uv caches a wheel as a symlink into ``archive-v0/``; following it (the
    ``copytree`` default) leaves a directory where uv later renames its own
    entry into place, which fails with EISDIR. The payload's targets are
    relative, so the target is copied verbatim, never resolved.
    """
    linkto = os.readlink(src)
    dst = Path(dst)
    staging = dst.parent / f".seed-link-{uuid.uuid4().hex}"
    os.symlink(linkto, staging)
    try:
        if dst.is_dir() and not dst.is_symlink():
            # A pre-fix seed copied the link target's contents here; uv cannot replace it.
            shutil.rmtree(dst)
        os.replace(staging, dst)  # atomic: replaces a file or an existing symlink
    finally:
        staging.unlink(missing_ok=True)


def _seed_entry(src: Path, dst: Path, root: Path) -> None:
    """Merge one payload cache entry, preserving uv's link entries.

    ``is_symlink()`` must be tested before ``is_dir()``: ``is_dir()`` follows
    links, and following them is exactly the bug this walker replaced. A link
    out of the cache is an unpacked-wheel file the bundle ships once, in its
    venv; recreated verbatim it would dangle, so its bytes are copied.
    """
    if src.is_symlink() and Path(os.path.realpath(src)).is_relative_to(root):
        _copy_seed_link(src, dst)
    elif src.is_symlink() or not src.is_dir():
        _copy_seed_file(src, dst)
    else:
        _seed_tree(src, dst, root)


def _seed_tree(src: Path, dst: Path, root: Path) -> None:
    """Merge one payload directory of the cache rooted at ``root``."""
    dst.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        _seed_entry(child, dst / child.name, root)


_SEED_MARKER_FULL = ".seeded"


_SEED_MARKER_SDISTS = ".seeded-sdists"


_SEED_MARKERS = frozenset({_SEED_MARKER_FULL, _SEED_MARKER_SDISTS})


def _merge_full_payload_cache(payload_cache: Path, seeded: Path, root: Path) -> None:
    """Merge the full payload cache, publishing ``archive-v0/`` before wheel links/pointers."""
    for entry in sorted(payload_cache.iterdir(), key=lambda entry: entry.name != "archive-v0"):
        if entry.name in _SEED_MARKERS:
            continue
        # Merge into whatever an earlier failed or killed seed left: skipping
        # an existing directory would record that partial copy as complete.
        _seed_entry(entry, seeded / entry.name, root)


def _merge_sdist_payload_cache(payload_cache: Path, seeded: Path, root: Path,
                               buckets: list[str], entries: list[Path]) -> None:
    """Merge planned sdist entries, publishing referenced ``archive-v0/`` buckets first."""
    if buckets:
        (seeded / "archive-v0").mkdir(parents=True, exist_ok=True)
        for bucket in buckets:
            _seed_entry(payload_cache / "archive-v0" / bucket, seeded / "archive-v0" / bucket, root)
    for rel in entries:
        target = seeded / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        _seed_entry(payload_cache / rel, target, root)
