"""BLK360 scans in the dashboard: local captures and maps, beside the API's.

A BLK360 G1 job (a Cyclone FIELD 360 folder copied off the phone) is registered as a capture; its
Reconstruct builds a reference map with `blk-eval build-map`, and Localize poses images against
that map with `blk-eval localize-images`, writing an ordinary localization run. None of it touches
the Placeframe API: these rows are this machine's bookkeeping, like an image folder's.

    data/blk/captures.json            {capture id: {id, name, path, recorded_at, setup_count, size_bytes}}
    data/blk/maps/<id>/record.json    {id, capture_session_id, created_at, status, error}
    data/blk/maps/<id>/...            build-map's output (map.json, stations/, crops/, viewer.bin, ...)

Rows are listed in the API's shapes, with "kind": "blk" so the page can offer only what applies.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BLK_ID_PREFIX = "b1c0"  # ids start with this, so a glance (or a log line) says which store a row is from


def _new_id() -> str:
    return BLK_ID_PREFIX + str(uuid.uuid4())[4:]


class BlkStore:
    def __init__(self, data_dir: Path) -> None:
        self.root = data_dir / "blk"
        self.index = self.root / "captures.json"
        self.maps = self.root / "maps"

    # ── captures ──────────────────────────────────────────────────────────

    @staticmethod
    def is_job(path: Path) -> bool:
        return (path / "databases" / "volluto.dba").is_file() and (path / "files" / "raw").is_dir()

    def _captures(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.index.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_captures(self, captures: dict[str, dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.index.write_text(json.dumps(captures, indent=1))

    def register(self, path: Path) -> dict[str, Any]:
        path = path.expanduser().resolve()
        if not self.is_job(path):
            raise ValueError(f"{path} is not a BLK360 job folder (needs databases/volluto.dba and files/raw/)")
        captures = self._captures()
        for entry in captures.values():
            if entry["path"] == str(path):
                return entry
        raw = path / "files" / "raw"
        setup_ids = sorted(p.name for p in raw.iterdir() if (p / "points").is_file())
        size = sum(f.stat().st_size for setup in setup_ids for f in (raw / setup).iterdir() if f.is_file())
        created = self._setup_times(path, setup_ids)
        entry = {
            "id": _new_id(),
            "name": path.name,
            "path": str(path),
            "setup_count": len(setup_ids),
            "size_bytes": size,
            "recorded_at": datetime.fromtimestamp(min(created), tz=timezone.utc).isoformat()
            if created
            else datetime.now(timezone.utc).isoformat(),
        }
        captures[entry["id"]] = entry
        self._save_captures(captures)
        return entry

    @staticmethod
    def _setup_times(path: Path, setup_ids: list[str]) -> list[int]:
        try:
            with sqlite3.connect(f"file:{path / 'databases' / 'volluto.dba'}?mode=ro", uri=True) as db:
                rows = db.execute("select Id_Remote, Created from MultiScanSetup").fetchall()
        except sqlite3.Error:
            return []
        return [int(created) for rid, created in rows if str(rid) in setup_ids]

    def capture(self, capture_id: str) -> dict[str, Any] | None:
        return self._captures().get(capture_id)

    def list_captures(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c["id"],
                "name": c["name"],
                "device_type": "BLK360 G1",
                "size_bytes": c["size_bytes"],
                "recorded_at": c["recorded_at"],
                "source_video": None,
                "is_spherical": False,
                "kind": "blk",
                "path": c["path"],
                "setup_count": c["setup_count"],
            }
            for c in self._captures().values()
        ]

    def rename_capture(self, capture_id: str, name: str) -> dict[str, Any]:
        captures = self._captures()
        captures[capture_id]["name"] = name
        self._save_captures(captures)
        return captures[capture_id]

    def delete_capture(self, capture_id: str, cascade: bool) -> None:
        maps = [m for m in self._records() if m["capture_session_id"] == capture_id]
        if maps and not cascade:
            raise ValueError("This BLK capture has maps; delete them first, or delete with their maps")
        for m in maps:
            self.delete_map(m["id"])
        captures = self._captures()
        captures.pop(capture_id, None)
        self._save_captures(captures)

    # ── maps ──────────────────────────────────────────────────────────────

    def map_dir(self, map_id: str) -> Path:
        return self.maps / map_id

    def is_map(self, map_id: str) -> bool:
        return (self.maps / map_id / "record.json").is_file()

    def create_map(self, capture_id: str) -> dict[str, Any]:
        if self.capture(capture_id) is None:
            raise ValueError(f"No BLK capture {capture_id}")
        record = {
            "id": _new_id(),
            "capture_session_id": capture_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "queued",
            "error": None,
        }
        self.map_dir(record["id"]).mkdir(parents=True)
        self.write_record(record)
        return record

    def write_record(self, record: dict[str, Any]) -> None:
        (self.map_dir(record["id"]) / "record.json").write_text(json.dumps(record, indent=1))

    def record(self, map_id: str) -> dict[str, Any]:
        return json.loads((self.map_dir(map_id) / "record.json").read_text())

    def _records(self) -> list[dict[str, Any]]:
        if not self.maps.is_dir():
            return []
        out = []
        for d in self.maps.iterdir():
            try:
                out.append(json.loads((d / "record.json").read_text()))
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def list_maps(self, live: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """Maps as Reconstruction rows. `live` is each running build's latest progress, by map id."""
        captures = self._captures()
        rows = []
        for r in self._records():
            manifest: dict[str, Any] = {}
            if r["status"] == "succeeded":
                try:
                    manifest = json.loads((self.map_dir(r["id"]) / "map.json").read_text())
                except (OSError, json.JSONDecodeError):
                    manifest = {}
            status = r["status"]
            progress = live.get(r["id"])
            if status == "running" and r["id"] not in live:
                status, r["error"] = "failed", r.get("error") or "Interrupted (the dashboard restarted while it ran)"
            phase = (progress or {}).get("phase")
            setups = manifest.get("setups", [])
            capture = captures.get(r["capture_session_id"], {})
            rows.append({
                "id": r["id"],
                "kind": "blk",
                "capture_session_id": r["capture_session_id"],
                "capture_name": capture.get("name"),
                "status": phase if status == "running" and phase else status,
                "created_at": r["created_at"],
                "error": r.get("error"),
                "progress_current": (progress or {}).get("current"),
                "progress_total": (progress or {}).get("total"),
                "queue_position": None,
                "queue_depth": None,
                "map_point_count": manifest.get("point_count"),
                "map_image_count": manifest.get("crop_count"),
                "cached_tar_path": None,
                "cached_png_path": None,
                "is_stereo": None,
                "total_frame_count": capture.get("setup_count"),
                "registered_frame_count": len(setups) if setups else None,
                "options": {},
                "options_diff": {},
                "localization_map_id": None,
                "label": r.get("label") or "BLK360 map",
                "alignment": None,
                "imu_scale": None,
                "blk": {
                    "loops": manifest.get("registration", {}).get("loops", []),
                    "setups": [
                        {
                            "name": s["station"],
                            "fitness_5cm": s["placement"]["fitness_5cm"],
                            "levelling_deg": s["levelling_deg"],
                            "coloured_fraction": s["coloured_fraction"],
                        }
                        for s in setups
                    ],
                }
                if manifest
                else None,
            })
        return rows

    def rename_map(self, map_id: str, name: str) -> None:
        record = self.record(map_id)
        record["label"] = name
        self.write_record(record)

    def delete_map(self, map_id: str) -> None:
        d = self.map_dir(map_id).resolve()
        if d.parent != self.maps.resolve():
            raise ValueError(f"No BLK map {map_id}")
        shutil.rmtree(d)
