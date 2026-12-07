from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from itertools import combinations

import torch
from numpy import float32, where
from numpy.linalg import norm
from numpy.typing import NDArray  # noqa: TID251
from torch import from_numpy, topk  # type: ignore

from reconstructor.job_context import JobContext
from reconstructor.uploader import put_artifact
from reconstructor.stages.extract_features import Features
from reconstructor.stages.prepare_capture import PreparedCapture, Rig

PAIRS_FILE = "pairs.txt"
PAIRS_WITH_SOURCE_FILE = "pairs_with_source.csv"


class PairSource(str, Enum):
    INTRA_FRAME_STEREO = "intra_frame_stereo"
    SEQUENTIAL = "sequential"
    RETRIEVAL = "retrieval"


@dataclass(frozen=True)
class Pair:
    image_a: str
    image_b: str
    source: PairSource


SOURCE_PRECEDENCE: tuple[PairSource, ...] = (
    PairSource.INTRA_FRAME_STEREO,
    PairSource.SEQUENTIAL,
    PairSource.RETRIEVAL,
)


def generate_pairs(context: JobContext, prepared: PreparedCapture, features: Features) -> list[Pair]:
    # Generate the pair candidates from the rigs, the global descriptors, and the pair options
    pairs = generate_image_pairs(
        prepared.rigs,
        features.global_descriptors,
        prepared.options.sequential_window_m(),
        prepared.options.retrieval_neighbors(),
        prepared.options.retrieval_min_score(),
    )

    # Upload the plain pairs file
    pairs_path = context.work_dir / PAIRS_FILE
    pairs_path.write_text("\n".join(f"{pair.image_a} {pair.image_b}" for pair in pairs))
    put_artifact(context.uploader, PAIRS_FILE, pairs_path.read_bytes())

    # Upload the pairs file with each pair's source, one row per pair in SOURCE_PRECEDENCE order
    pairs_by_source: dict[PairSource, list[Pair]] = {source: [] for source in SOURCE_PRECEDENCE}
    for pair in pairs:
        pairs_by_source[pair.source].append(pair)
    lines = ["image_a,image_b,source"]
    for source in SOURCE_PRECEDENCE:
        for pair in pairs_by_source[source]:
            lines.append(f"{pair.image_a},{pair.image_b},{source.value}")
    pairs_with_source_path = context.work_dir / PAIRS_WITH_SOURCE_FILE
    pairs_with_source_path.write_text("\n".join(lines) + "\n")
    put_artifact(context.uploader, PAIRS_WITH_SOURCE_FILE, pairs_with_source_path.read_bytes())

    # Return the pairs
    return pairs


def generate_image_pairs(
    rigs: dict[str, Rig],
    global_descriptors: dict[str, NDArray[float32]],
    sequential_window_m: float,
    retrieval_neighbors: int,
    retrieval_min_score: float,
) -> list[Pair]:
    # Pair every camera of a frame with every other camera of the same frame
    intra_frame_image_pairs = [
        (
            f"{rig_id}/{camera_a[0].id}/{frame_id}.jpg",
            f"{rig_id}/{camera_b[0].id}/{frame_id}.jpg",
        )
        for rig_id, rig in rigs.items()
        for frame_id in rig.frame_poses.keys()
        for camera_a, camera_b in combinations(rig.cameras.values(), 2)
    ]

    # Pair each frame with subsequent frames until cumulative translation distance exceeds sequential_window_m
    sequential_frame_pairs: list[tuple[tuple[str, str], tuple[str, str]]] = []
    for rig_id, rig in rigs.items():
        frame_ids = sorted(rig.frame_poses.keys(), key=int)
        translations = [rig.frame_poses[frame_id].translation for frame_id in frame_ids]
        for i in range(len(frame_ids)):
            cumulative_distance = 0.0
            for j in range(i + 1, len(frame_ids)):
                cumulative_distance += float(norm(translations[j] - translations[j - 1]))
                if cumulative_distance > sequential_window_m:
                    break
                sequential_frame_pairs.append(((rig_id, frame_ids[i]), (rig_id, frame_ids[j])))

    # Expand the sequential frame pairs into image pairs by crossing the two frames' cameras
    sequential_image_pairs = [
        (
            f"{rig_id_a}/{camera_a[0].id}/{frame_id_a}.jpg",
            f"{rig_id_b}/{camera_b[0].id}/{frame_id_b}.jpg",
        )
        for (rig_id_a, frame_id_a), (rig_id_b, frame_id_b) in sequential_frame_pairs
        for camera_a in rigs[rig_id_a].cameras.values()
        for camera_b in rigs[rig_id_b].cameras.values()
    ]

    # Collect each image's top retrieval_neighbors by descriptor similarity, dropping self-pairs and sub-minimum matches
    retrieval_image_pairs: list[tuple[str, str]] = []
    if retrieval_neighbors > 0 and global_descriptors:
        image_names = list(global_descriptors.keys())
        image_descriptors = torch.stack([from_numpy(global_descriptors[name]) for name in image_names])
        similarity = image_descriptors @ image_descriptors.t()
        scores = similarity.masked_fill(similarity < retrieval_min_score, float("-inf"))
        scores = scores.masked_fill(torch.eye(len(image_names), dtype=torch.bool, device=scores.device), float("-inf"))
        top_k = topk(scores, min(retrieval_neighbors, len(image_names)), dim=1)
        retrieval_indices = top_k.indices.cpu().numpy()
        retrieval_valid = top_k.values.isfinite().cpu().numpy()
        retrieval_image_pairs = [
            (image_names[int(i)], image_names[int(retrieval_indices[i, j])]) for i, j in zip(*where(retrieval_valid))
        ]

    # Claim each normalized pair for the first source in precedence, skipping self-pairs
    seen: dict[tuple[str, str], PairSource] = {}
    for source, candidate_pairs in [
        (PairSource.INTRA_FRAME_STEREO, intra_frame_image_pairs),
        (PairSource.SEQUENTIAL, sequential_image_pairs),
        (PairSource.RETRIEVAL, retrieval_image_pairs),
    ]:
        for a, b in candidate_pairs:
            if a == b:
                continue
            normalized = (a, b) if a <= b else (b, a)
            if normalized in seen:
                continue
            seen[normalized] = source

    # Return the claimed pairs in sorted order
    return [Pair(image_a=a, image_b=b, source=source) for (a, b), source in sorted(seen.items())]
