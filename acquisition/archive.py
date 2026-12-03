"""Lossless run archive: every recorded raw file of a finished run in one compressed HDF5 file.

Acquisition keeps writing one .npy/.npz per exposure (crash-safe, no compression during a scan).
`archive_run` later copies every file recorded in manifest.json into <run>/archive.h5
(gzip + byte shuffle, readable by any HDF5 tool), reads it back and checks every array against the
original, and only then (optionally) removes the originals. manifest.json is never changed;
archive.json records the archive checksum and which manifest entries it holds.

Analysis reads raw data through `load_raw`, which returns the original file when it exists and the
archived copy otherwise, so archived and unarchived runs give identical results.

    python -m acquisition.archive data/run_<timestamp> [--remove-originals]
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
from pathlib import Path

import numpy as np

from acquisition.session import MANIFEST, file_record, load_verified, sync_directory, utc_now

ARCHIVE = "archive.h5"
ARCHIVE_INFO = "archive.json"
FORMAT_VERSION = 1
CHUNK = 512  # 2D frames are stored in 512x512 tiles: one ROI or pixel reads only its tiles


def _h5():
    try:
        import h5py
    except ImportError as exc:  # only archived runs need it
        raise RuntimeError("h5py is required for archived runs: pip install -r requirements.txt") from exc
    return h5py


@functools.lru_cache(maxsize=8)
def _open(path: str, stamp: tuple):
    """Read-only archive handle, shared by all lazy datasets of one run (stamp: size + mtime)."""
    return _h5().File(path, "r")


def _archive_handle(root: Path):
    path = root / ARCHIVE
    st = path.stat()
    return _open(str(path), (st.st_size, st.st_mtime_ns))


def _decode(node) -> np.ndarray:
    """Dataset -> the exact numpy array that was stored (text arrays are kept as UTF-8 bytes)."""
    value = node[()]
    if node.attrs.get("numpy_kind") == "str":
        value = np.asarray(np.char.decode(np.asarray(value), "utf-8"), dtype=node.attrs["numpy_dtype"])
    return np.asarray(value)


def load_raw(root: Path, rel: str, lazy: bool = False):
    """A recorded raw file by its manifest name. .npy -> array (lazy=True: a read-only array-like
    that reads only the sliced tiles); .npz -> {name: array}. Raises FileNotFoundError when the
    file is neither on disk nor in the run's archive. Call load_verified first: it checks both."""
    root = Path(root)
    path = root / rel
    if path.exists():
        if rel.endswith(".npz"):
            with np.load(path, allow_pickle=False) as z:
                return {k: z[k] for k in z.files}
        return np.load(path, mmap_mode="r" if lazy else None, allow_pickle=False)
    if not (root / ARCHIVE).exists():
        raise FileNotFoundError(path)
    f = _archive_handle(root)
    if rel not in f:
        raise FileNotFoundError(f"{rel} is not in {root / ARCHIVE}")
    node = f[rel]
    if rel.endswith(".npz"):
        return {k: _decode(node[k]) for k in node}
    return node if lazy else _decode(node)


def archived_records(root: Path) -> tuple[dict, str | None]:
    """({manifest file name: manifest sha256}, problem) for a verified archive; ({}, None) if none."""
    info_path = Path(root) / ARCHIVE_INFO
    if not info_path.exists():
        return {}, None
    try:
        info = json.loads(info_path.read_text())
        actual = file_record(Path(root), info["file"])
    except (OSError, ValueError, KeyError) as exc:
        return {}, f"archive: unreadable ({exc})"
    if info["file"] != ARCHIVE or actual["bytes"] != info["bytes"] or actual["sha256"] != info["sha256"]:
        return {}, "archive: size or checksum mismatch"
    return {rel: e["sha256"] for rel, e in info["entries"].items()}, None


def _recorded(manifest: dict) -> dict[str, str]:
    """Every raw file recorded in the manifest -> its recorded sha256."""
    recs = list(manifest["references"].values()) + list(manifest.get("dark_exposures", []))
    for point in manifest["points"]:
        recs += [point[k] for k in ("hdx", "camera") if k in point]
        recs += point.get("hdx_exposures", [])
    return {r["file"]: r["sha256"] for r in recs}


def _write(group, name: str, arr: np.ndarray):
    arr = np.asarray(arr)
    attrs = {}
    if arr.dtype.kind == "U":
        attrs = {"numpy_kind": "str", "numpy_dtype": arr.dtype.str}
        arr = np.char.encode(arr, "utf-8")
    elif arr.dtype.kind not in "biuf":
        raise ValueError(f"{name}: unsupported array type {arr.dtype}")
    options = {}
    if arr.ndim >= 1 and arr.size > 1:
        options = {"compression": "gzip", "compression_opts": 4, "shuffle": True}
        if arr.ndim == 2:
            options["chunks"] = (min(CHUNK, arr.shape[0]), min(CHUNK, arr.shape[1]))
    ds = group.create_dataset(name, data=arr, **options)
    ds.attrs.update(attrs)


def _same(a: np.ndarray, b: np.ndarray) -> bool:
    return a.dtype == b.dtype and a.shape == b.shape and np.array_equal(a, b)


def archive_run(root: Path, remove_originals: bool = False) -> Path:
    """Archive a finished, fully verified run. Nothing is removed unless every array read back
    from the archive equals its original (dtype, shape and values)."""
    h5py = _h5()
    root = Path(root).resolve()
    if (root / ARCHIVE_INFO).exists():
        raise ValueError("Run is already archived")
    manifest, _, problems = load_verified(root)
    if manifest["status"] == "running":
        raise ValueError("Run has not finished; archive only finished runs")
    if problems:
        raise ValueError("Run does not verify; nothing archived:\n" + "\n".join(problems))
    recorded = _recorded(manifest)
    tmp = root / (ARCHIVE + ".tmp")
    try:
        with h5py.File(tmp, "w") as f:
            f.attrs["manifest"] = (root / MANIFEST).read_text()
            for rel in recorded:
                original = load_raw(root, rel)
                if isinstance(original, dict):
                    group = f.create_group(rel)
                    for key, arr in original.items():
                        _write(group, key, arr)
                else:
                    _write(f, rel, original)
        with tmp.open("rb+") as handle:
            os.fsync(handle.fileno())
        with h5py.File(tmp, "r") as f:  # read back: every array must equal its original
            for rel in recorded:
                original = load_raw(root, rel)
                if isinstance(original, dict):
                    if set(f[rel]) != set(original) or not all(_same(_decode(f[rel][k]), v)
                                                               for k, v in original.items()):
                        raise ValueError(f"Archive verification failed for {rel}")
                elif not _same(_decode(f[rel]), np.asarray(original)):
                    raise ValueError(f"Archive verification failed for {rel}")
        tmp.replace(root / ARCHIVE)
        sync_directory(root)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    info = {"format_version": FORMAT_VERSION, **file_record(root, ARCHIVE), "created_utc": utc_now(),
            "codec": "HDF5 gzip level 4 + shuffle (lossless)",
            "manifest_sha256": hashlib.sha256((root / MANIFEST).read_bytes()).hexdigest(),
            "entries": {rel: {"sha256": sha} for rel, sha in recorded.items()},
            "originals_removed": False}
    _write_info(root, info)
    if remove_originals:
        for rel in recorded:
            (root / rel).unlink()
        sync_directory(root)
        info["originals_removed"] = True
        _write_info(root, info)
    return root / ARCHIVE


def _write_info(root: Path, info: dict):
    tmp = root / (ARCHIVE_INFO + ".tmp")
    tmp.write_text(json.dumps(info, indent=2))
    with tmp.open("rb+") as handle:
        os.fsync(handle.fileno())
    tmp.replace(root / ARCHIVE_INFO)
    sync_directory(root)


def main():
    parser = argparse.ArgumentParser(description="Archive a finished run losslessly into archive.h5")
    parser.add_argument("run", type=Path)
    parser.add_argument("--remove-originals", action="store_true",
                        help="after verification, delete the .npy/.npz files now held in archive.h5")
    args = parser.parse_args()
    before = sum(p.stat().st_size for p in args.run.iterdir() if p.is_file())
    path = archive_run(args.run, args.remove_originals)
    after = sum(p.stat().st_size for p in args.run.iterdir() if p.is_file())
    print(f"Archived to {path} ({path.stat().st_size / 2**20:.1f} MiB); "
          f"run folder {before / 2**20:.1f} -> {after / 2**20:.1f} MiB")


if __name__ == "__main__":
    main()
