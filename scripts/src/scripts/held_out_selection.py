from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from placeframe_core.frames_csv import parse_frames_csv


@dataclass
class HeldOutSelectionOptions:
    target_count: int = 100


class HeldOutFrameSelector(Protocol):
    def __call__(self, frames_csv: str | bytes, options: HeldOutSelectionOptions) -> list[int]: ...


class StrideHeldOutSelector:
    def __call__(self, frames_csv: str | bytes, options: HeldOutSelectionOptions) -> list[int]:
        timestamps = [frame.timestamp_ms for frame in parse_frames_csv(frames_csv)]
        if not timestamps:
            return []
        if options.target_count <= 0:
            return []
        stride = max(1, len(timestamps) // options.target_count)
        return timestamps[stride // 2 :: stride]


_REGISTRY: dict[str, HeldOutFrameSelector] = {
    "stride": StrideHeldOutSelector(),
}


def get_selector(name: str) -> HeldOutFrameSelector:
    if name not in _REGISTRY:
        raise ValueError(f"Unknown held-out selector: {name!r}. Known: {sorted(_REGISTRY)}")
    return _REGISTRY[name]
