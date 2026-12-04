from __future__ import annotations

from json import dumps
from pathlib import Path

from numpy import array, array_equal, concatenate, int64, intp, savez_compressed, uint32

from reconstructor.matching import read_match_shard
from reconstructor.shards import MATCHES_FILE, SHARD_PAIRS_FILE


def test_read_match_shard_round_trip_including_empty_pairs(tmp_path: Path) -> None:
    matched_pair = ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg")
    empty_pair = ("rig0/camera0/1000.jpg", "rig1/camera0/500.jpg")
    match_indices = {
        matched_pair: (array([3, 11, 29], dtype=intp), array([7, 2, 40], dtype=intp)),
        empty_pair: (array([], dtype=intp), array([], dtype=intp)),
    }

    pair_names = [[image_a, image_b] for image_a, image_b in match_indices]
    match_offsets = [0]
    for indices_a, _indices_b in match_indices.values():
        match_offsets.append(match_offsets[-1] + len(indices_a))

    savez_compressed(
        tmp_path / MATCHES_FILE,
        pair_first=array([0, 1], dtype=int64),
        pair_second=array([1, 0], dtype=int64),
        match_a=concatenate([indices.astype(uint32, copy=False) for indices, _ in match_indices.values()]),
        match_b=concatenate([indices.astype(uint32, copy=False) for _, indices in match_indices.values()]),
        match_offsets=array(match_offsets, dtype=int64),
    )
    (tmp_path / SHARD_PAIRS_FILE).write_text(dumps(pair_names))

    restored = read_match_shard(tmp_path)

    assert set(restored) == set(match_indices)
    for pair, (indices_a, indices_b) in match_indices.items():
        assert array_equal(restored[pair][0], indices_a)
        assert array_equal(restored[pair][1], indices_b)
    assert restored[matched_pair][0].dtype == intp
    assert restored[matched_pair][1].dtype == intp
    assert restored[empty_pair][0].size == 0
    assert restored[empty_pair][1].size == 0
