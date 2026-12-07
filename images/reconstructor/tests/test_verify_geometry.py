from __future__ import annotations

import pytest

from reconstructor.stages.generate_pairs import Pair, PairSource
from reconstructor.stages import verify_geometry as verify_geometry_module
from reconstructor.stages.verify_geometry import partition_verification_shards


def _pair(image_a: str, image_b: str) -> Pair:
    return Pair(image_a=image_a, image_b=image_b, source=PairSource.INTRA_FRAME_STEREO)


def test_partition_never_splits_a_frame_pair_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_geometry_module, "VERIFY_SHARD_MAX_PAIRS", 3)
    frame_1000_to_1500 = _pair("rig0/cam0/1000.jpg", "rig0/cam0/1500.jpg")
    frame_1000_to_2000_first = _pair("rig0/cam0/1000.jpg", "rig0/cam0/2000.jpg")
    frame_1000_to_2000_second = _pair("rig0/cam0/1000.jpg", "rig0/cam1/2000.jpg")
    frame_1500_to_2000 = _pair("rig0/cam0/1500.jpg", "rig0/cam0/2000.jpg")
    frame_1000_to_2000_third = _pair("rig0/cam1/1000.jpg", "rig0/cam0/2000.jpg")
    pairs = [
        frame_1000_to_1500,
        frame_1000_to_2000_first,
        frame_1000_to_2000_second,
        frame_1500_to_2000,
        frame_1000_to_2000_third,
    ]

    shards = partition_verification_shards(pairs)

    assert shards == [
        [frame_1000_to_1500],
        [frame_1000_to_2000_first, frame_1000_to_2000_second, frame_1000_to_2000_third],
        [frame_1500_to_2000],
    ]


def test_partition_packs_groups_up_to_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_geometry_module, "VERIFY_SHARD_MAX_PAIRS", 4)
    first_group = [
        _pair("rig0/cam0/1000.jpg", "rig0/cam0/2000.jpg"),
        _pair("rig0/cam0/1000.jpg", "rig0/cam1/2000.jpg"),
    ]
    second_group = [
        _pair("rig0/cam0/3000.jpg", "rig0/cam0/4000.jpg"),
        _pair("rig0/cam0/3000.jpg", "rig0/cam1/4000.jpg"),
    ]
    third_group = [
        _pair("rig0/cam0/5000.jpg", "rig0/cam0/6000.jpg"),
        _pair("rig0/cam0/5000.jpg", "rig0/cam1/6000.jpg"),
    ]
    pairs = first_group + second_group + third_group

    shards = partition_verification_shards(pairs)

    assert shards == [first_group + second_group, third_group]


def test_partition_keeps_an_oversized_group_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_geometry_module, "VERIFY_SHARD_MAX_PAIRS", 5)
    pairs = [
        _pair("rig0/cam0/1000.jpg", "rig0/cam1/1000.jpg"),
        _pair("rig0/cam0/1000.jpg", "rig0/cam2/1000.jpg"),
        _pair("rig0/cam0/1000.jpg", "rig0/cam3/1000.jpg"),
        _pair("rig0/cam1/1000.jpg", "rig0/cam2/1000.jpg"),
        _pair("rig0/cam1/1000.jpg", "rig0/cam3/1000.jpg"),
        _pair("rig0/cam2/1000.jpg", "rig0/cam3/1000.jpg"),
    ]

    shards = partition_verification_shards(pairs)

    assert shards == [pairs]


def test_partition_is_deterministic_and_preserves_input_order() -> None:
    pairs = [
        _pair("rig0/cam0/1000.jpg", "rig0/cam1/1000.jpg"),
        _pair("rig0/cam0/1000.jpg", "rig0/cam0/2000.jpg"),
        _pair("rig0/cam0/1000.jpg", "rig0/cam1/2000.jpg"),
        _pair("rig0/cam0/3000.jpg", "rig0/cam1/3000.jpg"),
    ]

    first_partition = partition_verification_shards(pairs)
    second_partition = partition_verification_shards(pairs)

    assert first_partition == second_partition
    flattened = [pair for shard in first_partition for pair in shard]
    assert flattened == pairs
