"""Session directory + versioned manifest.

Layout (all paths in the manifest are relative to the session root):
    manifest.json            this record, rewritten atomically after every completed point
    dark.npz                 HDX background (raw exposures + mean)
    camera_dark.npy          camera background frame (RAW16), same settings as the scan frames
    NNNN_<dir>_<nm>nm.npz    HDX raw exposures for one point
    NNNN_<dir>_<nm>nm.npy    camera RAW16 frame for one point
    NNNN_<dir>_<nm>nm_frameJJJJ.npy, camera_dark_JJJJ.npy   repeat frames (camera_frames > 1)
    camera.log               camera process stderr

Raw files are never modified after they are recorded; analysis reads them and writes elsewhere.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path

import numpy as np

MANIFEST = "manifest.json"
FORMAT_VERSION = 3


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def save_spectra(path: Path, **arrays):
    """Publish a flushed .npz through an exclusive hard link, without overwriting raw data."""
    temporary = path.with_suffix(".tmp")
    if path.exists():
        raise FileExistsError(f"Raw file already exists: {path}")
    with temporary.open("xb") as output:
        np.savez_compressed(output, **arrays)
        output.flush()
        os.fsync(output.fileno())
    os.link(temporary, path)
    temporary.unlink()
    sync_directory(path.parent)


def sync_directory(path: Path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def file_record(root: Path, rel: str) -> dict:
    with (root / rel).open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    return {"file": rel, "bytes": (root / rel).stat().st_size, "sha256": digest}


def camera_frames(rec: dict) -> list[dict]:
    """Every repeat frame record of a camera record (point["camera"] or references["camera_dark"]).
    With repeats the record is the first frame plus "frames" (all of them); older runs have one."""
    return rec.get("frames", [rec])


def recorded_files(manifest: dict) -> list[dict]:
    """Every raw file record in a manifest (references, HDX darks, every point exposure/frame)."""
    recs = [r for ref in manifest["references"].values() for r in camera_frames(ref)]
    recs += manifest.get("dark_exposures", [])
    for point in manifest["points"]:
        recs += [point["hdx"]] if "hdx" in point else []
        recs += camera_frames(point["camera"]) if "camera" in point else []
        recs += point.get("hdx_exposures", [])
    return recs


def _check_record(root: Path, rec: dict) -> str | None:
    """Return a problem description, or None when the file matches its record."""
    path = (root / rec["file"]).resolve()
    if root.resolve() not in path.parents:
        return f"{rec['file']}: path leaves the session directory"
    if not path.is_file():
        return f"{rec['file']}: missing"
    actual = file_record(root, rec["file"])
    if actual["bytes"] != rec["bytes"] or actual["sha256"] != rec["sha256"]:
        return f"{rec['file']}: size or checksum mismatch"
    return None


class Session:
    def __init__(self, root: Path, info: dict):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        if any(p.name != "camera.log" for p in root.iterdir()):
            raise FileExistsError(f"{root} already holds a session")
        self.manifest = {"format_version": FORMAT_VERSION, "status": "running",
                         "created_utc": utc_now(), "finished_utc": None, "error": None,
                         **info, "references": {}, "points": []}
        self._write()

    def record(self, rel: str) -> dict:
        return file_record(self.root, rel)

    def set_reference(self, name: str, ref: dict):
        self.manifest["references"][name] = ref
        self._write()

    def add_point(self, point: dict):
        self.manifest["points"].append(point)
        self._write()

    def checkpoint(self):
        self._write()

    def finish(self, status: str, error: str | None = None):
        self.manifest.update(status=status, error=error, finished_utc=utc_now())
        self._write()

    def _write(self):
        tmp = self.root / (MANIFEST + ".tmp")
        with tmp.open("w") as f:
            json.dump(self.manifest, f, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.root / MANIFEST)
        sync_directory(self.root)


def load_verified(root: Path) -> tuple[dict, list[dict], list[str]]:
    """Read a session for re-analysis. Returns (manifest, points whose every raw file and every
    reference they depend on verifies, problems). A raw file may be on disk or, after
    acquisition.archive, inside the run's checksummed archive.h5; read it with archive.load_raw. A run whose status is still "running" was
    interrupted; its verified points are usable, nothing resumes automatically."""
    manifest = json.loads((root / MANIFEST).read_text())
    if manifest.get("format_version") not in (2, FORMAT_VERSION):
        raise ValueError(f"Unsupported manifest version {manifest.get('format_version')}")
    problems = []
    archive = None  # (archived records, problem), read only when a recorded file is not on disk

    def check(rec: dict) -> str | None:
        nonlocal archive
        problem = _check_record(root, rec)
        if problem is None or not problem.endswith(": missing"):
            return problem
        if archive is None:  # local import: the archive module itself uses load_verified
            from acquisition.archive import archived_records
            archive = archived_records(root)
            if archive[1]:
                problems.append(archive[1])
        return None if archive[0].get(rec["file"]) == rec["sha256"] else problem

    bad_refs = set()
    for name, ref in manifest["references"].items():
        for rec in camera_frames(ref):
            if (p := check(rec)) is not None:
                problems.append(f"reference {name}: {p}")
                bad_refs.add(name)
    for rec in manifest.get("dark_exposures", []):
        if (problem := check(rec)) is not None:
            problems.append(f"dark exposure: {problem}")
    good = []
    for pt in manifest["points"]:
        recs = ([pt["hdx"]] if "hdx" in pt else []) + (camera_frames(pt["camera"]) if "camera" in pt else [])
        point_problems = [p for rec in recs if (p := check(rec)) is not None]
        point_problems += [f"depends on invalid reference {r}" for r in pt.get("references", [])
                           if r in bad_refs or r not in manifest["references"]]
        for rec in pt.get("hdx_exposures", []):
            if (problem := check(rec)) is not None:
                point_problems.append(problem)
        if pt.get("status", "complete") != "complete":
            point_problems.append("partial point; recorded exposures retained for recovery")
        if not any(k in pt for k in ("hdx", "camera")):
            point_problems.append("no completed device measurement")
        if point_problems:
            problems += [f"point {pt['index']}: {p}" for p in point_problems]
        else:
            good.append(pt)
    recorded = {r["file"] for r in recorded_files(manifest)}
    orphans = sorted(p.name for p in root.iterdir() if p.suffix in (".npz", ".npy", ".tmp") and p.name not in recorded)
    if orphans:
        problems.append("unrecorded files (not trusted automatically): " + ", ".join(orphans))
    if manifest["status"] == "running":
        problems.append("run did not finish (interrupted); only verified points are listed")
    return manifest, good, problems
