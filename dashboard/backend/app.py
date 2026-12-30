"""Dashboard backend: a thin HTTP wrapper around `uv run howard-test`.

Every action the dashboard offers is literally the corresponding `howard-test` subcommand run as
a subprocess with `--json`, executed with cwd set to the placeframe repo root so `uv run` resolves
against *that* workspace (this project deliberately isn't a member of it — see dashboard/AGENTS.md
if that file exists, or the placeframe conversation history that motivated this layout).

Run with (from this directory): uv run uvicorn app:app --reload --port 8010
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
from collections.abc import Callable
from functools import partial
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, NoReturn

from litestar import Litestar, Request, delete, get, patch, post
from litestar.config.cors import CORSConfig
from litestar.exceptions import NotFoundException, ValidationException
from litestar.response import File, Response

from blk_store import BlkStore

PLACEFRAME_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PLACEFRAME_ROOT / "data"
RECONSTRUCTIONS_DIR = DATA_DIR / "reconstructions"
LOCALIZATIONS_DIR = DATA_DIR / "localizations"
# Mirrors howard_test.FUSION_RUNS_DIR: each offline fusion run's results.json and rendered frames.
FUSION_RUNS_DIR = DATA_DIR / "fusion" / "runs"
# Mirrors howard_test.LOCALIZATION_DETAILS_DIRNAME; this project is deliberately not a member of
# the placeframe workspace, so the name is duplicated rather than imported.
LOCALIZATION_DETAILS_DIRNAME = "details"
# Database images resolved for the Details view, keyed by reconstruction. Shared across runs:
# which pixels a COLMAP image name refers to depends on the reconstruction, not the query.
MAP_IMAGES_DIR = DATA_DIR / "map_images"
VISUALIZATIONS_DIR = DATA_DIR / "visualizations"
POSELESS_SETS_DIR = DATA_DIR / "poseless_sets"
ALIGNMENTS_DIR = DATA_DIR / "alignments"
# The video each spherical capture was imported from, as howard_test.record_capture_source writes it.
CAPTURE_SOURCES = DATA_DIR / "capture_sources.json"
POSELESS_SETS_INDEX = POSELESS_SETS_DIR / "index.json"
POSELESS_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".insv"}
# Localization runs compared against each other (howard-test compare-localizations writes these).
COMPARISONS_DIR = DATA_DIR / "comparisons"
# BLK360 scans: local captures and maps, built and localized against on this machine (see blk_store.py).
BLK = BlkStore(DATA_DIR)

# This backend runs from its own `uv`-managed venv (dashboard/backend/.venv); without stripping
# VIRTUAL_ENV, the `uv run howard-test` subprocess below inherits it and prints a spurious "doesn't
# match the project environment" warning to stderr on every invocation, polluting the error
# messages callers see when a real failure occurs.
_HOWARD_TEST_ENV = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}

# Wall-clock cap on a background reconstruct job's status-poll loop; mirrors howard_test.py's own
# RECONSTRUCTION_TIMEOUT_S so a stuck reconstruction doesn't poll forever.
RECONSTRUCT_POLL_TIMEOUT_S = 1800.0
RECONSTRUCT_POLL_INTERVAL_S = 3.0

JobKind = Literal["reconstruct", "visualize", "localize", "import", "icp", "merge", "imu_scale", "fusion", "blk_build"]
# Jobs that make a reconstruction from other reconstructions: the captures page lists these and shows
# each as a row until the reconstruction it makes is in the tree. The align page's (ICP matches and
# merges) start in a tab the operator may close at once, so nothing else would show them.
ALIGN_JOB_KINDS: frozenset[str] = frozenset({"icp", "merge", "imu_scale"})
JobStatus = Literal["running", "succeeded", "failed"]


@dataclass
class Job:
    id: str
    kind: JobKind
    status: JobStatus = "running"
    reconstruction_id: str | None = None
    run_id: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    # Where a long step has got to, e.g. {"phase": "extracting", "current": 120, "total": 416}.
    progress: dict[str, Any] | None = None
    # For a row of its own on the captures page: what it is making, and under which capture.
    label: str | None = None
    capture_session_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    # Something the operator should hear about once it is done, e.g. a merge that had to be thinned.
    notice: str | None = None


JOBS: dict[str, Job] = {}
# Keep references to in-flight background tasks; asyncio.create_task alone doesn't hold one and
# an unreferenced task can be garbage-collected mid-run.
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


def _run_howard_test_json(*args: str) -> Any:
    result = subprocess.run(
        ["uv", "run", "howard-test", *args, "--json"],
        cwd=PLACEFRAME_ROOT,
        env=_HOWARD_TEST_ENV,
        capture_output=True,
        text=True,
        check=False,
    )
    # A reconstruction landing in FAILED/CANCELLED makes the CLI exit 1 *after* printing its JSON
    # payload (see _report_reconstruction in howard_test.py) — that payload, with its `error`
    # field, is exactly what callers want, so a parseable stdout wins regardless of return code.
    if result.stdout.strip():
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError:
            pass
    raise RuntimeError(result.stderr.strip() or f"howard-test {' '.join(args)} exited {result.returncode}")


async def _run_howard_test_json_async(*args: str) -> Any:
    return await asyncio.to_thread(_run_howard_test_json, *args)


# howard-test reports progress on stderr, one JSON object per line behind this marker.
PROGRESS_MARKER = "@progress "


def _run_howard_test_json_streaming(*args: str, on_progress: Callable[[dict[str, Any]], None]) -> Any:
    """As _run_howard_test_json, but surfacing progress lines while the command runs.

    Extraction and upload take minutes with nothing to report at the end of them,
    so the caller is told where they have got to rather than left to guess.
    """
    return _run_json_streaming(["uv", "run", "howard-test", *args, "--json"], on_progress=on_progress)


def _run_json_streaming(command: list[str], on_progress: Callable[[dict[str, Any]], None]) -> Any:
    """Run a command that reports @progress lines on stderr and ends with a JSON line on stdout."""
    process = subprocess.Popen(  # noqa: S603
        command,
        cwd=PLACEFRAME_ROOT,
        env=_HOWARD_TEST_ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    messages: list[str] = []

    def drain_stderr() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            if line.startswith(PROGRESS_MARKER):
                try:
                    on_progress(json.loads(line[len(PROGRESS_MARKER) :]))
                except json.JSONDecodeError:
                    pass
            else:
                messages.append(line)

    # stderr is drained on its own thread: the command writes far more of it than a pipe holds,
    # and reading stdout first would block until it filled and deadlocked.
    reader = threading.Thread(target=drain_stderr, daemon=True)
    reader.start()
    stdout = process.stdout.read() if process.stdout else ""
    returncode = process.wait()
    reader.join(timeout=5)

    # Same contract as _run_howard_test_json: a parseable payload wins over the return code. The
    # payload is the last line; libraries the command uses (Open3D) may have printed before it.
    lines = [line for line in stdout.splitlines() if line.strip()]
    if lines:
        try:
            return json.loads(lines[-1])
        except json.JSONDecodeError:
            pass
    tail = "".join(messages[-20:]).strip()
    raise RuntimeError(tail or f"{' '.join(command[:6])} exited {returncode}")


def _run_howard_test_bytes(*args: str) -> bytes:
    result = subprocess.run(
        ["uv", "run", "howard-test", *args],
        cwd=PLACEFRAME_ROOT,
        env=_HOWARD_TEST_ENV,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(detail or f"howard-test {' '.join(args)} exited {result.returncode}")
    return result.stdout


async def _run_howard_test_bytes_async(*args: str) -> bytes:
    return await asyncio.to_thread(_run_howard_test_bytes, *args)


def _browse_directories(path: str | None, files: str | None = None) -> dict[str, Any]:
    requested = Path(path).expanduser().resolve() if path else Path.home()
    # The picker restores the last-used folder from localStorage, so `requested` can name a
    # directory that has since been deleted, renamed or unmounted. Opening the nearest surviving
    # ancestor keeps browsing possible: raising here left the dialog with no entries and no parent
    # to climb to, so there was no way to reach any other folder — the picker was simply stuck.
    target = next((p for p in (requested, *requested.parents) if p.is_dir()), None)
    if target is None:
        raise NotFoundException(f"Not a directory: {requested}")
    # `files` is a comma-separated suffix list (e.g. ".tar"); when given, matching files are listed
    # alongside the subdirectories so the same browser can pick a file.
    suffixes = {s.strip().lower() for s in files.split(",") if s.strip()} if files else set()
    try:
        children = sorted(
            (p for p in target.iterdir() if not p.name.startswith(".")),
            key=lambda p: p.name.lower(),
        )
    except PermissionError:
        children = []
    entries = [{"name": p.name, "path": str(p)} for p in children if p.is_dir()]
    file_entries = [
        {"name": p.name, "path": str(p)} for p in children if suffixes and p.is_file() and p.suffix.lower() in suffixes
    ]
    parent = str(target.parent) if target.parent != target else None
    return {
        "path": str(target),
        "parent": parent,
        "entries": entries,
        "files": file_entries,
        # Set only when the requested directory was missing and an ancestor was substituted, so the
        # UI can say why it opened somewhere other than where the user left off.
        "requested": str(requested) if target != requested else None,
    }


# Server-local directory browser for the Localize tab's image-directory picker. A plain
# `<input type=file webkitdirectory>` can't be used here — browsers never expose the absolute
# filesystem path of a picked directory, only a File list with paths relative to the picked root,
# and the CLI this dashboard wraps needs a real absolute path. Since the dashboard always runs on
# the same machine as the CLI (see module docstring), walking the real filesystem server-side and
# returning absolute paths is the direct equivalent of a native picker here.
@get("/api/browse-directories")
async def browse_directories(path: str | None = None, files: str | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(_browse_directories, path, files)


@get("/api/captures")
async def list_captures() -> list[dict[str, Any]]:
    captures: list[dict[str, Any]] = await _run_howard_test_json_async("captures")
    sources = await asyncio.to_thread(_read_capture_sources)
    blk = await asyncio.to_thread(BLK.list_captures)
    return [{**c, "source_video": sources.get(c["id"])} for c in captures] + blk


def _read_capture_sources() -> dict[str, str]:
    try:
        sources = json.loads(CAPTURE_SOURCES.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return sources if isinstance(sources, dict) else {}


# Whether a capture is spherical lives only in its manifest, which costs a fetch per capture — so
# it is asked for one capture at a time, when a dialog needs it, rather than added to the listing
# the tree polls.
@get("/api/captures/{capture_id:str}/info")
async def get_capture_info(capture_id: str) -> dict[str, Any]:
    return await _run_howard_test_json_async("capture-info", capture_id)


# `stats=false` skips each capture's mono/stereo + frame-count lookup (the API streams through the
# capture tar for those), so the dashboard can draw the tree at once and fill them in afterwards.
@get("/api/reconstructions")
async def list_reconstructions(stats: bool = True) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = await _run_howard_test_json_async(
        "reconstructions", *([] if stats else ["--no-frame-stats"])
    )
    names = await asyncio.to_thread(_load_reconstruction_names)
    for row in rows:
        if row["id"] in names:
            row["label"] = names[row["id"]]
    return rows + await asyncio.to_thread(BLK.list_maps, _blk_builds())


def _blk_builds() -> dict[str, dict[str, Any]]:
    """Each running BLK map build's latest progress, by map id."""
    return {
        job.reconstruction_id: job.progress or {}
        for job in JOBS.values()
        if job.kind == "blk_build" and job.status == "running" and job.reconstruction_id
    }


# Names given to reconstructions in the dashboard, by reconstruction id. The API has no way to
# change a reconstruction once made, so these live here and take the place of the label a copy
# carries in its manifest. Local to this machine, like an image folder's name.
RECONSTRUCTION_NAMES = DATA_DIR / "reconstruction_names.json"


def _load_reconstruction_names() -> dict[str, str]:
    try:
        return json.loads(RECONSTRUCTION_NAMES.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_reconstruction_name(reconstruction_id: str, name: str) -> None:
    names = _load_reconstruction_names()
    names[reconstruction_id] = name
    RECONSTRUCTION_NAMES.parent.mkdir(parents=True, exist_ok=True)
    RECONSTRUCTION_NAMES.write_text(json.dumps(names, indent=1))


@dataclass
class RenameReconstructionRequest:
    name: str


@patch("/api/reconstructions/{reconstruction_id:str}")
async def rename_reconstruction(reconstruction_id: str, data: RenameReconstructionRequest) -> dict[str, str]:
    name = data.name.strip()
    if not name:
        raise ValueError("A reconstruction's name can't be empty")
    if BLK.is_map(reconstruction_id):
        await asyncio.to_thread(BLK.rename_map, reconstruction_id, name)
        return {"id": reconstruction_id, "label": name}
    await asyncio.to_thread(_save_reconstruction_name, reconstruction_id, name)
    return {"id": reconstruction_id, "label": name}


# `cascade=true` also removes what would otherwise block or outlive the delete: the localization
# map (the API refuses while one exists), the local cached tar/PNG, and the local localization runs.
@delete("/api/reconstructions/{reconstruction_id:str}")
async def delete_reconstruction(reconstruction_id: str, cascade: bool = False) -> None:
    if BLK.is_map(reconstruction_id):
        if reconstruction_id in _blk_builds():
            raise ValueError("This BLK map is still being built")
        await asyncio.to_thread(BLK.delete_map, reconstruction_id)
        return
    # 204 No Content on success; a failure (including the API's "has an associated localization
    # map" refusal — see docker/api/src/routers/reconstructions.py) raises RuntimeError from
    # _run_howard_test_json, which the RuntimeError exception handler turns into a 500 with detail.
    await _run_howard_test_json_async("delete-reconstruction", reconstruction_id, *(["--cascade"] if cascade else []))


@post("/api/reconstructions/{reconstruction_id:str}/cancel")
async def cancel_reconstruction(reconstruction_id: str) -> dict[str, Any]:
    # The CLI also restarts the worker container when the job was running, so the GPU frees at once.
    return await _run_howard_test_json_async("cancel-reconstruction", reconstruction_id)


# The maps published to devices. This is the list a capture tool's map picker draws from, so the
# dashboard showing the same rows is how a mismatch between the two becomes visible instead of
# mysterious -- which it was, because a succeeded reconstruction is not a published map.
@get("/api/maps")
async def list_maps() -> list[dict[str, Any]]:
    return await _run_howard_test_json_async("maps")


@dataclass
class PublishMapRequest:
    reconstruction_id: str
    name: str | None = None


@post("/api/maps")
async def publish_map(data: PublishMapRequest) -> dict[str, Any]:
    args = ["publish-map", data.reconstruction_id]
    if data.name:
        args += ["--name", data.name]
    return await _run_howard_test_json_async(*args)


@delete("/api/maps/{map_id:str}")
async def unpublish_map(map_id: str) -> None:
    await _run_howard_test_json_async("unpublish-map", map_id)


@dataclass
class RenameCaptureRequest:
    name: str


# Renames the capture session itself (the API's own name), and keeps a linked image folder's local
# name in step so the row doesn't show two different names for the same thing.
@patch("/api/captures/{capture_id:str}")
async def rename_capture(capture_id: str, data: RenameCaptureRequest) -> dict[str, Any]:
    if BLK.capture(capture_id) is not None:
        return await asyncio.to_thread(BLK.rename_capture, capture_id, data.name)
    session = await _run_howard_test_json_async("rename-capture", capture_id, data.name)
    await asyncio.to_thread(_rename_linked_poseless_set, capture_id, data.name)
    return session


def _rename_linked_poseless_set(capture_id: str, name: str) -> None:
    index = _load_poseless_index()
    changed = False
    for entry in index.values():
        if entry.get("capture_session_id") == capture_id:
            entry["name"] = name
            changed = True
    if changed:
        _save_poseless_index(index)


# The capture's tar and row; `cascade=true` deletes its reconstructions (each cascading as above)
# first, which the API otherwise refuses. Also unlinks the image folder that uploaded it, if any,
# so the folder reappears as unlinked rather than pointing at a deleted capture.
@delete("/api/captures/{capture_id:str}")
async def delete_capture(capture_id: str, cascade: bool = False) -> None:
    if BLK.capture(capture_id) is not None:
        await asyncio.to_thread(BLK.delete_capture, capture_id, cascade)
        return
    await _run_howard_test_json_async("delete-capture", capture_id, *(["--cascade"] if cascade else []))
    await asyncio.to_thread(_unlink_poseless_capture, capture_id)


def _unlink_poseless_capture(capture_id: str) -> None:
    index = _load_poseless_index()
    changed = False
    for entry in index.values():
        if entry.get("capture_session_id") == capture_id:
            entry.pop("capture_session_id", None)
            entry.pop("focal_length", None)
            changed = True
    if changed:
        _save_poseless_index(index)


@dataclass
class ImportReconstructionRequest:
    tar_path: str
    # A tar carries one fixed reconstruction id, so importing the same tar twice is refused;
    # new_id imports it again as a separate copy.
    new_id: bool = False


# Uploads a reconstruction tar (metadata.json + artifacts, e.g. from `howard-test`'s export or an
# external pipeline) via `howard-test import-reconstruction`. A direct call rather than a job: the
# upload of a few-hundred-MB tar is seconds, not minutes. The API also creates the reconstruction's
# localization map, so the reconstruction can't be deleted until that map is.
def _resolve_tar(tar_path: str) -> str:
    tar = Path(tar_path).expanduser()
    if not tar.is_file():
        raise ValueError(f"Not a file: {tar}")
    if tar.suffix.lower() != ".tar":
        raise ValueError(f"Not a .tar file: {tar}")
    return str(tar.resolve())


@post("/api/reconstructions/import")
async def import_reconstruction(data: ImportReconstructionRequest) -> dict[str, Any]:
    tar = await asyncio.to_thread(_resolve_tar, data.tar_path)
    return await _run_howard_test_json_async("import-reconstruction", tar, *(["--new-id"] if data.new_id else []))


# Every localization run directory, finished or not. `results.json` (written by the CLI at the end)
# describes a finished run; until then `request.json` (written by start_localize, below) says what
# was asked for and `progress.json` how far it has got. A run with neither a result nor a live job
# was interrupted (e.g. the dashboard restarted mid-run) and is reported as incomplete.
def _run_job(run_id: str) -> Job | None:
    return next((job for job in JOBS.values() if job.kind == "localize" and job.run_id == run_id), None)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


@dataclass
class ImportRequest:
    path: str
    # Only meaningful for a reconstruction tar, which carries a fixed id.
    new_id: bool = False
    # Only meaningful for a video. None leaves each to the CLI's own default, which for
    # max_width is the width the rendered views can actually use.
    stride: int | None = None
    max_width: int | None = None


@dataclass
class AlignedMap:
    """Where one map sits in the aligned frame.

    Gravity is already solved -- every map is reconstructed gravity-aligned -- so the only free
    rotation is yaw about the up axis. Offering the other two would let a placement tilt a map out
    of the alignment it arrived with, which is the one part already known to be right.

    A point p in the map's own frame lands at `yaw(scale * p) + translation`.
    """

    reconstruction_id: str
    yaw_deg: float = 0.0
    translation: tuple[float, float, float] = (0.0, 0.0, 0.0)
    # 1.0 for anything whose scale is already metric -- a stereo baseline fixes it, and a free
    # scale there can only introduce error. Meaningful only for a map with no metric anchor.
    scale: float = 1.0


@dataclass
class AlignmentRequest:
    maps: list[AlignedMap]
    # The map left where it is, which the others are placed against. Without one the whole
    # assembly can drift and "aligned" names nothing in particular.
    reference_id: str
    name: str | None = None
    # Merge the aligned captures and reconstruct from them, rather than only writing the placement
    # out. The placement is still written either way, so what the merge was given stays inspectable.
    reconstruct: bool = False


# A coarse alignment is a starting placement, not a result: it is written out for inspection and
# for whatever consumes it next (rewriting each capture's frames.csv into a common frame, say),
# rather than being applied to anything here.
@post("/api/alignments")
async def save_alignment(data: AlignmentRequest) -> dict[str, Any]:
    if not any(m.reconstruction_id == data.reference_id for m in data.maps):
        raise ValidationException(f"reference_id {data.reference_id} is not one of the maps being aligned")
    alignment_id = str(uuid.uuid4())
    payload = {
        "id": alignment_id,
        "name": data.name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reference_id": data.reference_id,
        "convention": "a point p in a map's own frame lands at yaw(scale * p) + translation",
        "maps": [
            {
                "reconstruction_id": m.reconstruction_id,
                "yaw_deg": m.yaw_deg,
                "translation": list(m.translation),
                "scale": m.scale,
            }
            for m in data.maps
        ],
    }
    await asyncio.to_thread(_write_alignment, alignment_id, payload)
    if not data.reconstruct:
        return payload
    # The operator's name when they gave one: a merge is a capture they will go looking for later,
    # and "aligned 3f7c1a02" says nothing about which walks went into it.
    name = data.name or f"aligned {alignment_id[:8]}"
    job = Job(id=str(uuid.uuid4()), kind="merge", label=f"Merge: {name}")
    JOBS[job.id] = job
    _spawn(_run_aligned_merge_job(job, alignment_id, name))
    return {**payload, "job_id": job.id}


async def _run_aligned_merge_job(job: Job, alignment_id: str, name: str) -> None:
    def on_progress(progress: dict[str, Any]) -> None:
        job.progress = progress

    try:
        created = await asyncio.to_thread(
            partial(
                _run_howard_test_json_streaming,
                "merge-aligned",
                str(ALIGNMENTS_DIR / f"{alignment_id}.json"),
                "--name",
                name,
                on_progress=on_progress,
            )
        )
        job.result = created
        job.capture_session_id = created.get("capture_session_id")
        if created.get("stride_raised_from"):
            job.notice = (
                f"{name}: the captures were too large to upload whole, so every {created['stride']}th frame was kept. "
                "The reconstructor drops frames closer together than keyframe_min_distance_m anyway, so the frames "
                "lost first are ones it would not have used."
            )
        if created.get("reconstruction_id"):
            await _poll_reconstruction_until_terminal(job, {"id": created["reconstruction_id"]})
        else:
            job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


@dataclass
class IcpMatchRequest:
    reference_id: str
    candidate_id: str
    # The align page's placement of the candidate, ICP's starting point: p' = yaw(scale * p) + translation.
    yaw_deg: float
    translation: list[float]
    scale: float
    # False for a candidate that is metric already (a stereo map), whose scale ICP must not touch.
    fit_scale: bool = True
    # For the row the captures page shows while it runs: the copy lands under the candidate's capture.
    candidate_capture_session_id: str | None = None
    candidate_label: str | None = None
    reference_label: str | None = None


# ICP refines the placement against the reference's point cloud and imports the candidate, moved,
# as a new reconstruction under its own capture. The placement goes to ALIGNMENTS_DIR first, as a
# saved placement would, so what ICP started from stays inspectable.
@post("/api/icp-matches")
async def start_icp_match(data: IcpMatchRequest) -> dict[str, Any]:
    if data.reference_id == data.candidate_id:
        raise ValidationException("The candidate map is the reference; pick another reference")
    alignment_id = str(uuid.uuid4())
    placement = {"yaw_deg": data.yaw_deg, "translation": list(data.translation), "scale": data.scale}
    payload = {
        "id": alignment_id,
        "name": None,
        "kind": "icp",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reference_id": data.reference_id,
        "convention": "a point p in a map's own frame lands at yaw(scale * p) + translation",
        "maps": [
            {"reconstruction_id": data.candidate_id, **placement},
            {"reconstruction_id": data.reference_id, "yaw_deg": 0.0, "translation": [0.0, 0.0, 0.0], "scale": 1.0},
        ],
    }
    await asyncio.to_thread(_write_alignment, alignment_id, payload)
    reference = data.reference_label or data.reference_id[:8]
    job = Job(
        id=str(uuid.uuid4()),
        kind="icp",
        label=f"ICP match to {reference}",
        capture_session_id=data.candidate_capture_session_id,
    )
    JOBS[job.id] = job
    args = [
        "icp-align",
        data.candidate_id,
        "--reference",
        data.reference_id,
        "--placement",
        json.dumps(placement),
        "--fit-scale" if data.fit_scale else "--fixed-scale",
        "--label",
        f"ICP match to {reference}",
    ]
    _spawn(_run_icp_job(job, args))
    return {"job_id": job.id, "alignment_id": alignment_id}


async def _run_icp_job(job: Job, args: list[str]) -> None:
    def on_progress(progress: dict[str, Any]) -> None:
        job.progress = progress

    try:
        created = await asyncio.to_thread(partial(_run_howard_test_json_streaming, *args, on_progress=on_progress))
        job.result = created
        job.reconstruction_id = created["id"]
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


@dataclass
class ImuScaleRequest:
    # Omitted, howard-test uses the .insv recorded when the capture was imported on this machine.
    insv_path: str | None = None
    window_s: float | None = None
    # For the row the captures page shows while it runs: the copy lands under the map's capture.
    capture_session_id: str | None = None


# Fits the .insv's IMU to the map (howard-test imu-scale) and imports the map, scaled to metres and
# levelled, as a new reconstruction under the same capture. Seconds of fitting, but the map's tar is
# downloaded first if it is not cached, and the copy is a full upload, so it runs as a job.
@post("/api/reconstructions/{reconstruction_id:str}/imu-scale")
async def start_imu_scale(reconstruction_id: str, data: ImuScaleRequest) -> dict[str, Any]:
    args = ["imu-scale", reconstruction_id]
    if data.insv_path:
        args += ["--insv", str(await asyncio.to_thread(_insv_path, data.insv_path))]
    if data.window_s is not None:
        args += ["--window-s", str(data.window_s)]
    job = Job(
        id=str(uuid.uuid4()),
        kind="imu_scale",
        label="Metric scale from IMU",
        capture_session_id=data.capture_session_id,
    )
    JOBS[job.id] = job
    _spawn(_run_imu_scale_job(job, args))
    return {"job_id": job.id}


def _insv_path(path_str: str) -> Path:
    path = Path(path_str).expanduser()
    if not path.is_file() or path.suffix.lower() != ".insv":
        raise ValidationException(f"Not an .insv file: {path}")
    return path


async def _run_imu_scale_job(job: Job, args: list[str]) -> None:
    def on_progress(progress: dict[str, Any]) -> None:
        job.progress = progress

    try:
        created = await asyncio.to_thread(partial(_run_howard_test_json_streaming, *args, on_progress=on_progress))
        job.result = created
        job.reconstruction_id = created["id"]
        job.notice = _imu_scale_notice(created["imu_scale"])
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


# The fit always returns a scale; whether to believe it is what the operator needs told.
# panorama.imu_scale.rejection judges it, the same checks the reconstructor applies before scaling a
# map itself; the manual copy is still made, since looking at a doubtful one is how a fit is studied.
def _imu_scale_notice(report: dict[str, Any]) -> str:
    text = (
        f"Metric copy from IMU: {report['scale']:.4f} ± {report['scale_sigma']:.4f} m per map unit "
        f"(path {report['path_length_m']:.1f} m)."
    )
    reason = report.get("rejected_because")
    if reason:
        text += f" Caution: do not trust this scale, because {reason}."
    return text


def _write_alignment(alignment_id: str, payload: dict[str, Any]) -> None:
    ALIGNMENTS_DIR.mkdir(parents=True, exist_ok=True)
    (ALIGNMENTS_DIR / f"{alignment_id}.json").write_text(json.dumps(payload, indent=2))


@get("/api/alignments")
async def list_alignments() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_read_alignments)


def _read_alignments() -> list[dict[str, Any]]:
    if not ALIGNMENTS_DIR.exists():
        return []
    rows = [_read_json(path) for path in ALIGNMENTS_DIR.glob("*.json")]
    return sorted((r for r in rows if r), key=lambda r: r.get("created_at") or "", reverse=True)


@dataclass
class VideoEstimateRequest:
    """What a capture built from this video at these settings would weigh."""

    path: str
    stride: int | None = None
    max_width: int | None = None


# Separate from /api/import so the dialog can price a setting before committing to it: the API
# rejects an oversized body outright, and an extraction that only reveals its size on upload has
# already spent the minutes by then.
@post("/api/import/estimate")
async def import_estimate(data: VideoEstimateRequest) -> dict[str, Any]:
    path = await asyncio.to_thread(_video_path, data.path)
    return await _run_howard_test_json_async("inspect-video", str(path), *_video_flags(data.stride, data.max_width))


def _video_path(path_str: str) -> Path:
    path = Path(path_str).expanduser()
    if not path.is_file() or path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValidationException(f"Not a video file: {path}")
    return path


# Only what decides the frames a capture holds. The layout and field of view used to be passed here
# too, which meant the estimate priced one width and the extraction built another, since the default
# width is derived from the field of view; importing no longer chooses either, so both agree again.
def _video_flags(stride: int | None, max_width: int | None) -> list[str]:
    flags: list[str] = []
    if stride is not None:
        flags += ["--stride", str(stride)]
    if max_width is not None:
        flags += ["--max-width", str(max_width)]
    return flags


def _tar_kind(path: Path) -> str:
    """Which kind of tar this is, from what it carries rather than what it is called.

    A capture tar is what a device records -- a manifest and the frames themselves.
    A reconstruction tar is what an export produces -- metadata plus a finished map's
    artifacts. Both end in .tar, and the two are not interchangeable: feeding one to
    the other's importer fails deep inside with a missing-member error that names a
    file the user never heard of.
    """
    with tarfile.open(path) as tar:
        for member in tar:
            if member.name == "metadata.json":
                return "reconstruction_tar"
            if member.name == "manifest.json":
                return "capture_tar"
    raise ValueError(
        f"{path.name} has neither metadata.json (a reconstruction export) nor manifest.json "
        "(a capture), so it is not a tar this can import"
    )


def _classify_import(path_str: str) -> tuple[str, Path]:
    """What the Import button was pointed at: a folder of images, a capture tar, a
    reconstruction tar, or a spherical video. A video that declares no spherical
    projection is an ordinary video, which nothing here can reconstruct yet."""
    path = Path(path_str).expanduser()
    if path.is_dir() and BLK.is_job(path):
        return "blk_job", path.resolve()
    if path.is_dir():
        return "image_folder", path
    if not path.is_file():
        raise ValueError(f"Not a file or folder: {path}")
    suffix = path.suffix.lower()
    if suffix == ".tar":
        return _tar_kind(path), path.resolve()
    if suffix in VIDEO_EXTENSIONS:
        # Only the projection matters here; the size estimate costs frame decodes and the
        # Import dialog asks for it separately, as the settings it prices are changed.
        projection = _run_howard_test_json("inspect-video", str(path), "--no-estimate")["projection"]
        if projection is None:
            raise ValueError(
                f"{path.name} is an ordinary (non-spherical) video. Only spherical video is supported so far: "
                "a 360 camera's own file declares its projection, and this one declares none."
            )
        if projection != "EQUIRECTANGULAR":
            raise ValueError(f"{path.name} is a {projection.lower()} video; only equirectangular is supported")
        return "spherical_video", path.resolve()
    raise ValueError(f"Cannot import {path.name}: expected a folder of images, a .tar, or a video")


# A folder and a tar are quick; a video is minutes of extraction and upload, so it returns a job the
# tree follows. It stops at the capture: which views a sphere is cut into is a per-reconstruction
# choice, so importing settles only what the capture holds and Reconstruct decides the rest.
@post("/api/import")
async def import_path(data: ImportRequest) -> dict[str, Any]:
    kind, path = await asyncio.to_thread(_classify_import, data.path)
    if kind == "image_folder":
        return {"kind": kind, "image_set": await asyncio.to_thread(_register_poseless_set, str(path))}
    if kind == "blk_job":
        return {"kind": kind, "capture": await asyncio.to_thread(BLK.register, path)}
    if kind == "reconstruction_tar":
        arguments = ["import-reconstruction", str(path), *(["--new-id"] if data.new_id else [])]
        return {"kind": kind, "reconstruction": await _run_howard_test_json_async(*arguments)}
    if kind == "capture_tar":
        # A capture arrives as recorded, with no reconstruction yet; it lands in the tree for the
        # operator to reconstruct, in the same state as one uploaded from a device.
        return {"kind": kind, "capture": await _run_howard_test_json_async("upload", str(path))}

    job = Job(id=str(uuid.uuid4()), kind="import")
    JOBS[job.id] = job
    _spawn(_run_spherical_import_job(job, path, data.stride, data.max_width))
    return {"kind": kind, "job_id": job.id, "name": path.stem}


def _list_localizations() -> list[dict[str, Any]]:
    if not LOCALIZATIONS_DIR.exists():
        return []
    runs: list[dict[str, Any]] = []
    for run_dir in LOCALIZATIONS_DIR.iterdir():
        if not run_dir.is_dir():
            continue
        data = _read_json(run_dir / "results.json")
        request = _read_json(run_dir / "request.json") or {}
        progress = _read_json(run_dir / "progress.json")
        job = _run_job(run_dir.name)
        source = data or request
        images = (data or {}).get("images", [])
        if data is not None:
            status, error = "done", None
        elif job is not None and job.status == "running":
            status, error = "running", None
        elif job is not None and job.status == "failed":
            status, error = "failed", job.error
        else:
            status, error = "incomplete", None
        runs.append({
            "run_id": source.get("run_id", run_dir.name),
            "reconstruction_id": source.get("reconstruction_id"),
            "created_at": source.get("created_at"),
            "image_dir": source.get("image_dir"),
            "use_chunking": source.get("use_chunking"),
            "fov_deg": source.get("fov_deg") or request.get("fov_deg"),
            "status": status,
            "error": error,
            "progress": progress,
            "image_count": len(images) if data is not None else (progress or {}).get("total", 0),
            "valid_count": sum(1 for img in images if img.get("status") == "ok"),
            # BLK runs: the grade asked for, and how many poses reached reference grade (null when the
            # run records no per-pose grades, e.g. runs from before grades existed).
            "grade": source.get("grade") or request.get("grade"),
            "reference_count": (
                sum(1 for img in images if img.get("status") == "ok" and img.get("grade") == "reference")
                if any("grade" in img for img in images)
                else None
            ),
        })
    runs.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return runs


def _delete_localization(run_id: str) -> None:
    run_dir = (LOCALIZATIONS_DIR / run_id).resolve()
    if run_dir.parent != LOCALIZATIONS_DIR.resolve() or not run_dir.is_dir():
        raise NotFoundException(f"No localization run {run_id}")
    job = _run_job(run_id)
    if job is not None and job.status == "running":
        raise ValueError(f"Localization run {run_id} is still running")
    shutil.rmtree(run_dir)


@delete("/api/localizations/{run_id:str}")
async def delete_localization(run_id: str) -> None:
    await asyncio.to_thread(_delete_localization, run_id)


# Offline fusion (howard-test offline-fusion): a localization recording replayed against a map, VPS
# and fusion run on this machine and every frame rendered. request.json is written up front so the
# run is listed (with its progress) while it works; results.json describes a finished one.
@dataclass
class FusionRequest:
    reconstruction_id: str
    tar_path: str
    # offline_fusion.VpsParams / FusionParams fields under "vps" / "fusion"; omitted ones take the
    # device's values.
    params: dict[str, Any] = field(default_factory=dict)


def _fusion_job(run_id: str) -> Job | None:
    return next((job for job in JOBS.values() if job.kind == "fusion" and job.run_id == run_id), None)


@post("/api/fusion")
async def start_fusion(data: FusionRequest) -> dict[str, str]:
    tar = await asyncio.to_thread(_resolve_tar, data.tar_path)
    run_id = str(uuid.uuid4())
    job = Job(id=str(uuid.uuid4()), kind="fusion", reconstruction_id=data.reconstruction_id, run_id=run_id)
    JOBS[job.id] = job

    def write_request() -> None:
        run_dir = FUSION_RUNS_DIR / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "request.json").write_text(
            json.dumps({
                "run_id": run_id,
                "reconstruction_id": data.reconstruction_id,
                "recording_tar": tar,
                "recording": Path(tar).stem,
                "params": data.params,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })
        )

    await asyncio.to_thread(write_request)
    _spawn(_run_fusion_job(job, data, tar, run_id))
    return {"job_id": job.id, "run_id": run_id}


async def _run_fusion_job(job: Job, data: FusionRequest, tar: str, run_id: str) -> None:
    def record(progress: dict[str, Any]) -> None:
        job.progress = progress

    try:
        job.result = await asyncio.to_thread(
            partial(
                _run_howard_test_json_streaming,
                "offline-fusion",
                data.reconstruction_id,
                tar,
                "--params-json",
                json.dumps(data.params),
                "--run-id",
                run_id,
                on_progress=record,
            )
        )
        job.progress = None
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


def _list_fusion_runs() -> list[dict[str, Any]]:
    if not FUSION_RUNS_DIR.exists():
        return []
    runs: list[dict[str, Any]] = []
    for run_dir in FUSION_RUNS_DIR.iterdir():
        if not run_dir.is_dir():
            continue
        result = _read_json(run_dir / "results.json")
        request = _read_json(run_dir / "request.json")
        source = result or request or {}
        job = _fusion_job(run_dir.name)
        if result is not None:
            status, error = "done", None
        elif job is not None and job.status == "running":
            status, error = "running", None
        elif job is not None and job.status == "failed":
            status, error = "failed", job.error
        else:
            status, error = "incomplete", None
        requests = (result or {}).get("requests", [])
        runs.append({
            "run_id": source.get("run_id", run_dir.name),
            "reconstruction_id": source.get("reconstruction_id"),
            "recording": source.get("recording"),
            "created_at": source.get("created_at"),
            # What was asked for (only the parameters changed from the device's), not results.json's full set.
            "params": (request or source).get("params"),
            "status": status,
            "error": error,
            "progress": job.progress if job is not None and status == "running" else None,
            "frame_count": (result or {}).get("frame_count"),
            "request_count": len(requests),
            "accepted_count": sum(1 for r in requests if r.get("status") == "accepted"),
            "rejected_count": sum(1 for r in requests if r.get("status") == "rejected"),
        })
    runs.sort(key=lambda r: r["created_at"] or "", reverse=True)
    return runs


@get("/api/fusion-runs")
async def list_fusion_runs() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_fusion_runs)


@get("/api/fusion-runs/{run_id:str}")
async def get_fusion_run(run_id: str) -> dict[str, Any]:
    result = await asyncio.to_thread(_read_json, FUSION_RUNS_DIR / run_id / "results.json")
    if result is None:
        raise NotFoundException(f"No finished fusion run {run_id}")
    return result


@get("/api/fusion-runs/{run_id:str}/frames/{index:int}")
async def get_fusion_frame(run_id: str, index: int) -> File:
    path = FUSION_RUNS_DIR / run_id / "frames" / f"{index}.jpg"
    if not await asyncio.to_thread(path.is_file):
        raise NotFoundException(f"Fusion run {run_id} has no frame {index}")
    # A run's frames never change once rendered (a new run gets a new id), so the browser may keep them.
    return File(path=path, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400, immutable"})


def _delete_fusion_run(run_id: str) -> None:
    run_dir = (FUSION_RUNS_DIR / run_id).resolve()
    if run_dir.parent != FUSION_RUNS_DIR.resolve() or not run_dir.is_dir():
        raise NotFoundException(f"No fusion run {run_id}")
    job = _fusion_job(run_id)
    if job is not None and job.status == "running":
        raise ValueError(f"Fusion run {run_id} is still running")
    shutil.rmtree(run_dir)


@delete("/api/fusion-runs/{run_id:str}")
async def delete_fusion_run(run_id: str) -> None:
    await asyncio.to_thread(_delete_fusion_run, run_id)


@get("/api/localizations")
async def list_localizations() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_localizations)


# "Poseless image sets" (Reconstruct tab): a plain sequentially-ordered folder of images with no
# known camera pose (e.g. frames extracted from a video). Registering one here is purely local
# bookkeeping — no placeframe capture session exists yet, just a reference to a server-local
# directory plus a display name, persisted to POSELESS_SETS_INDEX so the table survives a dashboard
# restart. The actual capture upload + synthetic-trajectory reconstruction only happens when
# "Reconstruct" is clicked, via `howard-test reconstruct-poseless` (scripts/src/scripts/howard_test.py).
def _load_poseless_index() -> dict[str, dict[str, Any]]:
    if not POSELESS_SETS_INDEX.exists():
        return {}
    try:
        return json.loads(POSELESS_SETS_INDEX.read_text())
    except json.JSONDecodeError:
        return {}


def _save_poseless_index(index: dict[str, dict[str, Any]]) -> None:
    POSELESS_SETS_DIR.mkdir(parents=True, exist_ok=True)
    POSELESS_SETS_INDEX.write_text(json.dumps(index))


def _scan_poseless_images(path: Path) -> tuple[int, str]:
    images = [p for p in path.iterdir() if p.is_file() and p.suffix.lower() in POSELESS_IMAGE_EXTENSIONS]
    if not images:
        raise ValueError(f"No images (.jpg/.jpeg/.png) found in {path}")
    earliest_mtime = min(p.stat().st_mtime for p in images)
    recorded_at = datetime.fromtimestamp(earliest_mtime, tz=timezone.utc).isoformat()
    return len(images), recorded_at


def _register_poseless_set(path_str: str) -> dict[str, Any]:
    path = Path(path_str).expanduser().resolve()
    if not path.is_dir():
        raise NotFoundException(f"Not a directory: {path}")
    image_count, recorded_at = _scan_poseless_images(path)
    entry = {
        "id": str(uuid.uuid4()),
        "name": path.name,
        "path": str(path),
        "image_count": image_count,
        "recorded_at": recorded_at,
    }
    index = _load_poseless_index()
    index[entry["id"]] = entry
    _save_poseless_index(index)
    return entry


@dataclass
class RegisterPoselessSetRequest:
    path: str


@post("/api/poseless-sets")
async def register_poseless_set(data: RegisterPoselessSetRequest) -> dict[str, Any]:
    return await asyncio.to_thread(_register_poseless_set, data.path)


@get("/api/poseless-sets")
async def list_poseless_sets() -> list[dict[str, Any]]:
    entries = list((await asyncio.to_thread(_load_poseless_index)).values())
    entries.sort(key=lambda e: e["recorded_at"], reverse=True)
    return entries


@dataclass
class RenamePoselessSetRequest:
    name: str


def _rename_poseless_set(set_id: str, name: str) -> dict[str, Any]:
    index = _load_poseless_index()
    entry = index.get(set_id)
    if entry is None:
        raise NotFoundException(f"No poseless image set {set_id}")
    entry["name"] = name
    _save_poseless_index(index)
    return entry


@patch("/api/poseless-sets/{set_id:str}")
async def rename_poseless_set(set_id: str, data: RenamePoselessSetRequest) -> dict[str, Any]:
    return await asyncio.to_thread(_rename_poseless_set, set_id, data.name)


@dataclass
class ReconstructRequest:
    capture_id: str
    options_json: str | None = None


@dataclass
class VisualizeRequest:
    reconstruction_id: str


@dataclass
class LocalizeRequest:
    reconstruction_id: str
    image_dir: str
    retrieval_top_k: int | None = None
    ransac_threshold: float | None = None
    use_chunking: bool = True
    # Horizontal field of view of the query images. Needed when they did not come from the map
    # capture's own camera, which a spherical map never has a pinhole one to offer.
    fov_deg: float | None = None
    # Record per-query diagnostics so the Details view has something to show. Off by default:
    # it adds roughly 50-200 KB per image on disk.
    detail: bool = False
    # BLK maps only: "localization" (the CLI's default) poses frames passing the looser gates and
    # marks each pose's grade; "reference" poses only frames precise enough to be ground truth.
    grade: str | None = None


@dataclass
class SaveTableRequest:
    output_path: str


@dataclass
class SaveImagesRequest:
    output_dir: str


@dataclass
class ExportPosesRequest:
    reconstruction_id: str
    output_path: str


@post("/api/reconstruct")
async def start_reconstruct(data: ReconstructRequest) -> dict[str, str]:
    if BLK.capture(data.capture_id) is not None:
        return await _start_blk_build(data.capture_id)
    job = Job(id=str(uuid.uuid4()), kind="reconstruct")
    JOBS[job.id] = job
    _spawn(_run_reconstruct_job(job, data.capture_id, data.options_json))
    return {"job_id": job.id}


@dataclass
class PoselessReconstructRequest:
    focal_length: float
    # None reconstructs every image in the folder; a count thins towards it.
    target_keyframes: int | None = None
    options_json: str | None = None


@post("/api/poseless-sets/{set_id:str}/reconstruct")
async def start_poseless_reconstruct(set_id: str, data: PoselessReconstructRequest) -> dict[str, str]:
    index = await asyncio.to_thread(_load_poseless_index)
    entry = index.get(set_id)
    if entry is None:
        raise NotFoundException(f"No poseless image set {set_id}")
    # A folder's capture is uploaded once and reused, so all its reconstructions nest under one
    # capture. The focal length is baked into that capture's manifest at upload, so a different
    # focal length needs a fresh capture (which then becomes the folder's linked one).
    reuse = entry.get("capture_session_id") if entry.get("focal_length") == data.focal_length else None
    job = Job(id=str(uuid.uuid4()), kind="reconstruct")
    JOBS[job.id] = job
    _spawn(
        _run_poseless_reconstruct_job(
            job, set_id, entry, data.focal_length, data.target_keyframes, data.options_json, reuse
        )
    )
    return {"job_id": job.id}


@post("/api/visualize")
async def start_visualize(data: VisualizeRequest) -> dict[str, str]:
    job = Job(id=str(uuid.uuid4()), kind="visualize", reconstruction_id=data.reconstruction_id)
    JOBS[job.id] = job
    _spawn(_run_visualize_job(job, data.reconstruction_id))
    return {"job_id": job.id}


@post("/api/localize")
async def start_localize(data: LocalizeRequest) -> dict[str, str]:
    # The run id is generated here, up front, rather than left to the CLI to generate — that way
    # the frontend can start polling GET /api/localizations/{run_id}/progress the moment the job
    # id comes back, instead of waiting for the whole (possibly slow, many-image) subprocess to
    # finish and report its own run_id in job.result.
    run_id = str(uuid.uuid4())
    job = Job(id=str(uuid.uuid4()), kind="localize", reconstruction_id=data.reconstruction_id, run_id=run_id)
    JOBS[job.id] = job
    # Recorded before the CLI starts so the run is listed under its reconstruction straight away,
    # with its progress, rather than appearing only once results.json lands.
    await asyncio.to_thread(_write_localize_request, run_id, data)
    if BLK.is_map(data.reconstruction_id):
        _spawn(_run_blk_localize_job(job, data, run_id))
        return {"job_id": job.id, "run_id": run_id}
    _spawn(_run_localize_job(job, data, run_id))
    return {"job_id": job.id, "run_id": run_id}


def _write_localize_request(run_id: str, data: LocalizeRequest) -> None:
    run_dir = LOCALIZATIONS_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "request.json").write_text(
        json.dumps({
            "run_id": run_id,
            "reconstruction_id": data.reconstruction_id,
            "image_dir": data.image_dir,
            "use_chunking": data.use_chunking,
            "fov_deg": data.fov_deg,
            "grade": data.grade,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
    )


def _raise_poll_timeout(reconstruction_id: str | None) -> NoReturn:
    raise TimeoutError(f"Reconstruction {reconstruction_id} did not finish within {RECONSTRUCT_POLL_TIMEOUT_S}s")


async def _poll_reconstruction_until_terminal(job: Job, created: dict[str, Any]) -> None:
    job.reconstruction_id = created["id"]
    job.result = created

    deadline = time.monotonic() + RECONSTRUCT_POLL_TIMEOUT_S
    status = created
    # .get, not ["status"]: a caller that only learned the reconstruction's id -- the merge job,
    # whose CLI reports an id and nothing else -- has no status to offer, and reading one straight
    # off raised a KeyError that reached the operator as "Merge failed: 'status'" on a merge that
    # had in fact worked. Absent means "not terminal yet", which the first poll then settles.
    while status.get("status") not in ("succeeded", "failed", "cancelled"):
        if time.monotonic() > deadline:
            _raise_poll_timeout(job.reconstruction_id)
        await asyncio.sleep(RECONSTRUCT_POLL_INTERVAL_S)
        # --cache: once the reconstruction succeeds, download and cache its tar locally so
        # the Visualize tab's "Create PNG" doesn't re-download it.
        status = await _run_howard_test_json_async("show", job.reconstruction_id, "--cache")
        job.result = status

    if status.get("status") == "succeeded":
        job.status = "succeeded"
    else:
        job.status = "failed"
        job.error = status.get("error") or f"Reconstruction ended as {status.get('status')}"


async def _run_reconstruct_job(job: Job, capture_id: str, options_json: str | None) -> None:
    try:
        create_args = ["reconstruct", capture_id]
        if options_json:
            create_args += ["--options-json", options_json]
        created = await _run_howard_test_json_async(*create_args)
        await _poll_reconstruction_until_terminal(job, created)
    except Exception as exc:  # subprocess/parse failure, timeout, etc. — surfaced to the poller
        job.status = "failed"
        job.error = str(exc)


def _link_poseless_capture(set_id: str, capture_session_id: str, focal_length: float) -> None:
    index = _load_poseless_index()
    if set_id in index:
        index[set_id]["capture_session_id"] = capture_session_id
        index[set_id]["focal_length"] = focal_length
        _save_poseless_index(index)


async def _run_poseless_reconstruct_job(
    job: Job,
    set_id: str,
    entry: dict[str, Any],
    focal_length: float,
    target_keyframes: int | None,
    options_json: str | None,
    reuse_capture_id: str | None,
) -> None:
    create_args = ["reconstruct-poseless", entry["path"], "--name", entry["name"], "--focal-length", str(focal_length)]
    if target_keyframes is not None:
        create_args += ["--target-keyframes", str(target_keyframes)]
    if options_json:
        create_args += ["--options-json", options_json]
    if reuse_capture_id:
        create_args += ["--capture-id", reuse_capture_id]
    try:
        created = await _run_howard_test_json_async(*create_args)
        if created.get("capture_session_id"):
            await asyncio.to_thread(_link_poseless_capture, set_id, created["capture_session_id"], focal_length)
        await _poll_reconstruction_until_terminal(job, created)
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


async def _run_spherical_import_job(
    job: Job,
    video: Path,
    stride: int | None = None,
    max_width: int | None = None,
) -> None:
    """Extract and upload a spherical video as a capture. No reconstruction follows."""

    def record(progress: dict[str, Any]) -> None:
        job.progress = progress

    try:
        capture = await asyncio.to_thread(
            partial(
                _run_howard_test_json_streaming,
                "import-spherical",
                str(video),
                "--name",
                video.stem,
                *_video_flags(stride, max_width),
                on_progress=record,
            )
        )
        job.progress = None
        job.result = capture
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


async def _run_visualize_job(job: Job, reconstruction_id: str) -> None:
    try:
        job.result = await _run_howard_test_json_async("visualize", reconstruction_id)
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


async def _run_localize_job(job: Job, data: LocalizeRequest, run_id: str) -> None:
    try:
        args = ["localize", data.reconstruction_id, data.image_dir, "--run-id", run_id]
        if data.retrieval_top_k is not None:
            args += ["--retrieval-top-k", str(data.retrieval_top_k)]
        if data.ransac_threshold is not None:
            args += ["--ransac-threshold", str(data.ransac_threshold)]
        if data.fov_deg is not None:
            args += ["--fov-deg", str(data.fov_deg)]
        args.append("--use-chunking" if data.use_chunking else "--no-chunking")
        if data.detail:
            args.append("--detail")
        job.result = await _run_howard_test_json_async(*args)
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


def _job_to_dict(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status,
        "reconstruction_id": job.reconstruction_id,
        "run_id": job.run_id,
        "result": job.result,
        "error": job.error,
        "progress": job.progress,
        "label": job.label,
        "capture_session_id": job.capture_session_id,
        "created_at": job.created_at,
        "notice": job.notice,
    }


@get("/api/jobs/{job_id:str}")
async def get_job(job_id: str) -> dict[str, Any]:
    job = JOBS.get(job_id)
    if job is None:
        raise NotFoundException(f"No job {job_id}")
    return _job_to_dict(job)


# The align page's jobs, for the captures page to show as rows. Jobs live in this process only, so a
# backend restart forgets them -- and stops any that were running, as it stops every job.
@get("/api/jobs")
async def list_align_jobs() -> list[dict[str, Any]]:
    jobs = sorted((j for j in JOBS.values() if j.kind in ALIGN_JOB_KINDS), key=lambda j: j.created_at, reverse=True)
    return [_job_to_dict(j) for j in jobs]


# A finished job's row goes once the operator has seen it: a failure stays until dismissed, so it
# cannot vanish unread.
@delete("/api/jobs/{job_id:str}")
async def dismiss_job(job_id: str) -> None:
    job = JOBS.get(job_id)
    if job is None:
        raise NotFoundException(f"No job {job_id}")
    if job.status == "running":
        raise ValidationException("The job is still running")
    del JOBS[job_id]


@get("/api/reconstructions/{reconstruction_id:str}/png")
async def get_png(reconstruction_id: str) -> File:
    path = RECONSTRUCTIONS_DIR / f"{reconstruction_id}.png"
    if not path.exists():
        raise NotFoundException("No PNG cached for this reconstruction yet — run Create PNG first")
    return File(path=path, media_type="image/png")


@get("/api/reconstructions/{reconstruction_id:str}/points")
async def get_points(reconstruction_id: str) -> Response[bytes]:
    if BLK.is_map(reconstruction_id):
        payload = BLK.map_dir(reconstruction_id) / "viewer.bin"
        if not await asyncio.to_thread(payload.is_file):
            raise NotFoundException(f"BLK map {reconstruction_id} has no point cloud yet")
        return Response(content=await asyncio.to_thread(payload.read_bytes), media_type="application/octet-stream")
    # Raw passthrough of `howard-test points`'s binary stdout (count, then flat float32 xyz, then
    # flat uint8 rgb) — see that command's docstring in howard_test.py. The interactive viewer
    # parses this directly with DataView/typed-array views; no JSON round trip either side.
    data = await _run_howard_test_bytes_async("points", reconstruction_id)
    return Response(content=data, media_type="application/octet-stream")


@get("/api/reconstructions/{reconstruction_id:str}/frames")
async def get_reconstruction_frames(reconstruction_id: str) -> dict[str, Any]:
    # Each registered frame's pose, observations and thumbnail, in the row shape a localization
    # run's images use. The first call reads the reconstruction and capture tars (seconds to a
    # minute for a large spherical map); howard-test caches the listing, which this then serves.
    # A listing cached before frame previews were written has no previews folder; howard-test
    # rebuilds that one.
    cached = RECONSTRUCTIONS_DIR / f"{reconstruction_id}.frames.json"
    previews = _frame_previews_dir(reconstruction_id)
    if await asyncio.to_thread(cached.exists) and await asyncio.to_thread(previews.is_dir):
        return json.loads(await asyncio.to_thread(cached.read_text))
    return await _run_howard_test_json_async("reconstruction-frames", reconstruction_id)


def _frame_previews_dir(reconstruction_id: str) -> Path:
    # Must match howard_test._frame_previews_dir: the frames listing writes the files this serves.
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.frames"


@get("/api/reconstructions/{reconstruction_id:str}/frames/{index:int}/image")
async def get_reconstruction_frame_image(reconstruction_id: str, index: int) -> File:
    # The frame's preview, written when its frames listing was built; absent for a frame whose
    # capture images aren't available (an imported reconstruction).
    path = _frame_previews_dir(reconstruction_id) / f"{index}.jpg"
    if not await asyncio.to_thread(path.is_file):
        raise NotFoundException(f"Reconstruction {reconstruction_id} has no preview for frame {index}")
    # A succeeded reconstruction never changes, so neither do its frames' previews.
    return File(path=path, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400, immutable"})


@get("/api/reconstructions/{reconstruction_id:str}/frames/{index:int}/detail")
async def get_reconstruction_frame_detail(reconstruction_id: str, index: int) -> dict[str, Any]:
    """One frame's images and keypoints, with the images already resolved to pixels.

    Resolving them here rather than per image request means one `map-images` run for the whole
    frame (a spherical frame is twelve views), so the dialog's image requests are just file reads.
    """
    detail: dict[str, Any] = await _run_howard_test_json_async(
        "reconstruction-frame-detail", reconstruction_id, str(index)
    )
    images: list[dict[str, Any]] = detail.get("images", [])
    cache_dir = MAP_IMAGES_DIR / reconstruction_id
    missing = [image for image in images if not (cache_dir / _map_image_cache_name(image["name"])).exists()]
    if missing:
        # --size is the width COLMAP recorded, for the same reason as the localization pair images:
        # the keypoints are in that frame, so a render at any other size would misplace them.
        await _run_howard_test_json_async(
            "map-images",
            reconstruction_id,
            str(cache_dir),
            "--size",
            str(missing[0]["width"]),
            *(argument for image in missing for argument in ("--name", image["name"])),
        )
    return detail


@get("/api/reconstructions/{reconstruction_id:str}/map-image")
async def get_reconstruction_map_image(reconstruction_id: str, name: str) -> File:
    # Served from the cache the frame detail request fills; `name` is a COLMAP image name.
    cached = MAP_IMAGES_DIR / reconstruction_id / _map_image_cache_name(name)
    if not await asyncio.to_thread(cached.exists):
        raise NotFoundException(f"Image {name} has not been resolved; open the frame's details first")
    return File(path=cached, media_type="image/jpeg", filename=cached.name)


@get("/api/localizations/{run_id:str}")
async def get_localization(run_id: str) -> dict[str, Any]:
    path = LOCALIZATIONS_DIR / run_id / "results.json"
    if not path.exists():
        raise NotFoundException(f"No localization run {run_id}")
    return json.loads(path.read_text())


@get("/api/localizations/{run_id:str}/progress")
async def get_localization_progress(run_id: str) -> dict[str, Any]:
    # The CLI writes this file the instant it starts (completed=0, total=<image count>) and
    # rewrites it after each image, so it's readable well before results.json exists. If the
    # subprocess hasn't even created the run directory yet (a brief window right after the job
    # is spawned), report an empty/unknown progress rather than 404 — the frontend treats that as
    # "still starting" instead of an error.
    path = LOCALIZATIONS_DIR / run_id / "progress.json"
    if not path.exists():
        return {"completed": 0, "total": 0}
    return json.loads(path.read_text())


def _map_image_cache_name(image_name: str) -> str:
    # Must match howard_test.map_image_cache_name: that command writes the files this serves.
    return image_name.replace("/", "__")


def _localization_image_entry(run_id: str, index: int) -> dict[str, Any]:
    path = LOCALIZATIONS_DIR / run_id / "results.json"
    if not path.exists():
        raise NotFoundException(f"No localization run {run_id}")
    result = json.loads(path.read_text())
    for entry in result.get("images", []):
        if entry.get("index") == index:
            return {"entry": entry, "reconstruction_id": result.get("reconstruction_id")}
    raise NotFoundException(f"Run {run_id} has no image {index}")


@get("/api/localizations/{run_id:str}/images/{index:int}/detail")
async def get_localization_detail(run_id: str, index: int) -> dict[str, Any]:
    # Out of line from results.json on purpose: one query's correspondence arrays outweigh every
    # pose in the run, so the run table stays small and this is fetched only when someone opens
    # a single image. Written only for runs localized with `--detail`.
    path = LOCALIZATIONS_DIR / run_id / LOCALIZATION_DETAILS_DIRNAME / f"{index}.json"
    if not path.exists():
        raise NotFoundException(
            f"No detail for image {index} of run {run_id}. Re-run the localization with Detail enabled."
        )
    return json.loads(path.read_text())


@get("/api/localizations/{run_id:str}/images/{index:int}/image")
async def get_localization_query_image(run_id: str, index: int) -> File:
    """The query image at full resolution, for drawing correspondences over.

    The run only stores a 200x150 thumbnail inline, which is far too small to show feature
    matches on. Images are referenced by their original path and never copied into the run, so
    this can legitimately 404 for an old run whose source folder has since moved.
    """
    entry = _localization_image_entry(run_id, index)["entry"]
    source = entry.get("path")
    if not source:
        raise NotFoundException(f"Image {index} of run {run_id} has no source path")
    path = Path(source)
    if not await asyncio.to_thread(path.is_file):
        raise NotFoundException(f"Query image no longer on disk: {source}")
    return File(path=path, media_type="image/jpeg", filename=path.name)


@get("/api/localizations/{run_id:str}/images/{index:int}/pairs/{rank:int}/image")
async def get_localization_pair_image(run_id: str, index: int, rank: int) -> File:
    """One retrieved database image, resolved to pixels and cached on disk.

    Nothing server-side holds these. A rig capture's images sit in the capture tar under the
    same name COLMAP recorded; a spherical capture's are renders the reconstructor discarded and
    have to be reproduced from the equirectangular frame. `howard-test map-images` handles both.

    The whole detail's worth of names is resolved on the first miss rather than one per request:
    each call pays `uv run` startup plus an API round trip, so twelve lazy calls would make
    opening a dialog feel broken. One subprocess warms every pane.
    """
    detail_path = LOCALIZATIONS_DIR / run_id / LOCALIZATION_DETAILS_DIRNAME / f"{index}.json"
    if not detail_path.exists():
        raise NotFoundException(f"No detail for image {index} of run {run_id}")
    detail = json.loads(detail_path.read_text())
    pairs = detail.get("pairs", [])
    if not 0 <= rank < len(pairs):
        raise NotFoundException(f"Image {index} of run {run_id} has no pair at rank {rank}")

    reconstruction_id = detail.get("reconstruction_id") or _localization_image_entry(run_id, index)["reconstruction_id"]
    name = pairs[rank]["name"]
    if BLK.is_map(str(reconstruction_id)):
        # A BLK run's "pairs" are laser-scan crops; blk_eval's localizer saved each one it refers to.
        crop = BLK.map_dir(str(reconstruction_id)) / "crop_images" / (name.replace("/", "__") + ".jpg")
        if not crop.is_file():
            raise NotFoundException(f"BLK crop image {name} is missing")
        return File(path=crop, media_type="image/jpeg", filename=crop.name)
    cache_dir = MAP_IMAGES_DIR / str(reconstruction_id)
    cached = cache_dir / _map_image_cache_name(name)

    if not cached.exists():
        # --size is the width COLMAP recorded for these views. A spherical map's panes are
        # re-rendered, and the keypoints drawn over them are expressed in that frame, so a
        # render at the reconstruction's configured size would misplace every overlay if the
        # two ever disagreed.
        await _run_howard_test_json_async(
            "map-images",
            str(reconstruction_id),
            str(cache_dir),
            "--size",
            str(pairs[rank]["width"]),
            *(argument for pair in pairs for argument in ("--name", pair["name"])),
        )

    if not cached.exists():
        raise NotFoundException(f"Could not resolve database image {name}")
    return File(path=cached, media_type="image/jpeg", filename=cached.name)


@post("/api/localizations/{run_id:str}/save-table")
async def save_localization_table(run_id: str, data: SaveTableRequest) -> dict[str, Any]:
    return await _run_howard_test_json_async("localize-save-table", run_id, data.output_path)


@post("/api/localizations/{run_id:str}/save-images")
async def save_localization_images(run_id: str, data: SaveImagesRequest) -> dict[str, Any]:
    return await _run_howard_test_json_async("localize-save-images", run_id, data.output_dir)


@post("/api/tools/export-poses")
async def export_poses(data: ExportPosesRequest) -> dict[str, Any]:
    return await _run_howard_test_json_async("export-poses", data.reconstruction_id, data.output_path)


@dataclass
class ExportZipRequest:
    output_path: str


@post("/api/reconstructions/{reconstruction_id:str}/export-zip")
async def export_reconstruction_zip(reconstruction_id: str, data: ExportZipRequest) -> dict[str, Any]:
    return await _run_howard_test_json_async("export-zip", reconstruction_id, data.output_path)


@dataclass
class ExportViewsRequest:
    output_dir: str
    layout: str
    view_fov_deg: float
    size: int


# Which views a sphere yields is decided by the layout and field of view alone, so this belongs to
# the capture: every reconstruction of one capture would otherwise re-render the same images. The
# reconstructor's own renders are never uploaded, so there is nothing to copy either way. Minutes
# for a long capture, so the dialog waits on it, the same shape as export-zip.
@post("/api/captures/{capture_id:str}/export-views")
async def export_capture_views(capture_id: str, data: ExportViewsRequest) -> dict[str, Any]:
    return await _run_howard_test_json_async(
        "export-views",
        capture_id,
        data.output_dir,
        "--layout",
        data.layout,
        "--view-fov-deg",
        str(data.view_fov_deg),
        "--size",
        str(data.size),
    )


@dataclass
class ScreenshotRequest:
    plot_title: str
    image_base64: str
    localization_id: str | None = None


_UNSAFE_TITLE_CHARS = re.compile(r"[^A-Za-z0-9._ -]")
_CAPTURE_FILENAME = re.compile(r"^(?P<title>.+)_capture(?P<n>\d+)\.png$")


def _sanitize_title(title: str) -> str:
    cleaned = _UNSAFE_TITLE_CHARS.sub("_", title.strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or "reconstruction"


def _next_capture_path(folder: Path, prefix: str) -> Path:
    numbers = [int(m["n"]) for f in folder.glob(f"{prefix}_capture*.png") if (m := _CAPTURE_FILENAME.match(f.name))]
    next_n = max(numbers) + 1 if numbers else 0
    return folder / f"{prefix}_capture{next_n}.png"


@post("/api/screenshots")
async def save_screenshot(data: ScreenshotRequest) -> dict[str, str]:
    # All viewer captures go to one flat data/visualizations/ folder now, prefixed by the first 4
    # characters of the identifying id — the localization run id when viewing a localization,
    # otherwise the plot title (which defaults to the reconstruction id) for a plain reconstruction
    # view. 4 chars isn't collision-proof, but this is a scratch/inspection folder, not a durable
    # store — see dashboard/project.md if this needs to become collision-safe later.
    identifier = data.localization_id or data.plot_title
    prefix = _sanitize_title(identifier)[:4]
    VISUALIZATIONS_DIR.mkdir(parents=True, exist_ok=True)
    path = _next_capture_path(VISUALIZATIONS_DIR, prefix)
    path.write_bytes(base64.b64decode(data.image_base64))
    return {"path": str(path)}


# ── BLK360 maps ──────────────────────────────────────────────────────────
# blk-eval runs in the placeframe workspace venv, which holds PyTorch for the ALIKED matcher. Open3D
# (registration only) is not a workspace dependency, so the build layers it on for that one run.
_BLK_EVAL = ["uv", "run", "--no-sync", "python", "-m", "scripts.blk_eval"]
_BLK_EVAL_WITH_OPEN3D = ["uv", "run", "--no-sync", "--with", "open3d", "python", "-m", "scripts.blk_eval"]
# One BLK localization at a time: each holds ~2.5 GB of GPU memory for its matcher, and beside the
# localizer container two of them overflow an 8 GB card. A second run waits here (listed as running at 0).
_BLK_GPU = asyncio.Semaphore(1)


async def _start_blk_build(capture_id: str) -> dict[str, str]:
    record = await asyncio.to_thread(BLK.create_map, capture_id)
    job = Job(
        id=str(uuid.uuid4()),
        kind="blk_build",
        reconstruction_id=record["id"],
        capture_session_id=capture_id,
        label="BLK360 map",
    )
    JOBS[job.id] = job
    _spawn(_run_blk_build_job(job, record, capture_id))
    return {"job_id": job.id, "reconstruction_id": record["id"]}


async def _run_blk_build_job(job: Job, record: dict[str, Any], capture_id: str) -> None:
    def on_progress(progress: dict[str, Any]) -> None:
        job.progress = progress

    capture = BLK.capture(capture_id) or {}
    record["status"] = "running"
    await asyncio.to_thread(BLK.write_record, record)
    try:
        job.result = await asyncio.to_thread(
            partial(
                _run_json_streaming,
                [*_BLK_EVAL_WITH_OPEN3D, "build-map", capture["path"], "--out", str(BLK.map_dir(record["id"]))],
                on_progress=on_progress,
            )
        )
        record["status"], job.status = "succeeded", "succeeded"
    except Exception as exc:
        record["status"], record["error"] = "failed", str(exc)
        job.status, job.error = "failed", str(exc)
    finally:
        job.progress = None
        await asyncio.to_thread(BLK.write_record, record)


async def _run_blk_localize_job(job: Job, data: LocalizeRequest, run_id: str) -> None:
    args = [
        *_BLK_EVAL,
        "localize-images",
        str(BLK.map_dir(data.reconstruction_id)),
        data.image_dir,
        "--run-dir",
        str(LOCALIZATIONS_DIR / run_id),
        "--run-id",
        run_id,
        "--reconstruction-id",
        data.reconstruction_id,
    ]
    if data.fov_deg is not None:
        args += ["--fov-deg", str(data.fov_deg)]
    if data.detail:
        args.append("--detail")
    if data.grade is not None:
        args += ["--grade", data.grade]
    try:
        async with _BLK_GPU:
            job.result = await asyncio.to_thread(partial(_run_json_streaming, args, on_progress=lambda _p: None))
        job.status = "succeeded"
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)


# ── Comparisons ──────────────────────────────────────────────────────────
@dataclass
class ComparisonRequest:
    reference_run_id: str
    run_id: str
    # Fit a Sim(3) to the paired poses even when a stored alignment links the two maps.
    fit: bool = False
    # Score only against the reference run's reference-grade poses (BLK runs grade each pose).
    reference_grade_only: bool = False


@post("/api/comparisons")
async def create_comparison(data: ComparisonRequest) -> dict[str, Any]:
    if data.reference_run_id == data.run_id:
        raise ValidationException("Pick two different runs")
    args = [
        "compare-localizations",
        data.reference_run_id,
        data.run_id,
        *(["--fit"] if data.fit else []),
        *(["--reference-grade-only"] if data.reference_grade_only else []),
    ]
    return await _run_howard_test_json_async(*args)


def _list_comparisons() -> list[dict[str, Any]]:
    if not COMPARISONS_DIR.is_dir():
        return []
    rows = []
    for path in COMPARISONS_DIR.glob("*.json"):
        record = _read_json(path)
        if record:
            rows.append({k: v for k, v in record.items() if k != "rows"})
    return sorted(rows, key=lambda r: r.get("created_at") or "", reverse=True)


@get("/api/comparisons")
async def list_comparisons() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_list_comparisons)


def _comparison_path(comparison_id: str) -> Path:
    path = (COMPARISONS_DIR / f"{comparison_id}.json").resolve()
    if path.parent != COMPARISONS_DIR.resolve() or not path.is_file():
        raise NotFoundException(f"No comparison {comparison_id}")
    return path


@get("/api/comparisons/{comparison_id:str}")
async def get_comparison(comparison_id: str) -> dict[str, Any]:
    path = await asyncio.to_thread(_comparison_path, comparison_id)
    return json.loads(await asyncio.to_thread(path.read_text))


@delete("/api/comparisons/{comparison_id:str}")
async def delete_comparison(comparison_id: str) -> None:
    path = await asyncio.to_thread(_comparison_path, comparison_id)
    await asyncio.to_thread(path.unlink)


def _exception_handler(_: Request[Any, Any, Any], exc: Exception) -> Response[dict[str, str]]:
    return Response({"detail": str(exc)}, status_code=500)


cors_config = CORSConfig(allow_origins=["http://localhost:5174", "http://127.0.0.1:5174"])

app = Litestar(
    route_handlers=[
        browse_directories,
        list_captures,
        list_reconstructions,
        delete_reconstruction,
        cancel_reconstruction,
        start_icp_match,
        start_imu_scale,
        list_align_jobs,
        dismiss_job,
        list_maps,
        publish_map,
        unpublish_map,
        delete_capture,
        rename_capture,
        rename_reconstruction,
        import_reconstruction,
        import_path,
        import_estimate,
        save_alignment,
        list_alignments,
        list_localizations,
        start_fusion,
        list_fusion_runs,
        get_fusion_run,
        get_fusion_frame,
        delete_fusion_run,
        delete_localization,
        register_poseless_set,
        list_poseless_sets,
        rename_poseless_set,
        start_reconstruct,
        start_poseless_reconstruct,
        start_visualize,
        start_localize,
        get_job,
        get_png,
        get_points,
        get_reconstruction_frames,
        get_reconstruction_frame_image,
        get_reconstruction_frame_detail,
        get_reconstruction_map_image,
        get_localization,
        get_localization_progress,
        get_localization_detail,
        get_localization_query_image,
        get_localization_pair_image,
        save_localization_table,
        save_localization_images,
        export_poses,
        export_reconstruction_zip,
        export_capture_views,
        get_capture_info,
        save_screenshot,
        create_comparison,
        list_comparisons,
        get_comparison,
        delete_comparison,
    ],
    cors_config=cors_config,
    exception_handlers={RuntimeError: _exception_handler, ValueError: _exception_handler},
)
