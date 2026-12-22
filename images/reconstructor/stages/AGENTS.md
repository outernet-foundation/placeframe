# images/reconstructor/stages/

## What this is

The reconstructor's stage modules — one per pipeline stage. The sequencer runs the modules in order.

## Constraints

- **Never split a frame-pair group across verification shards.** The kernel's rig pass aggregates every camera pair of a frame pair inside one invocation. An arbitrary split therefore silently breaks rig verification.
- **`apply_rig_config` requires cameras and images to exist first** — `apply_rig_config` matches images to rig sensors by the config's `image_prefix` and check-fails when a rig camera has no image yet.
- **`apply_rig_config` is where COLMAP assigns the rig ids** — `read_all_rigs()` right after `apply_rig_config` collects ids that did not exist before the apply.
- **The pinned pycolmap's `update_two_view_geometry` is a silent no-op on a missing row** — replay into the rebuilt database inserts via `write_two_view_geometry` instead.
- **The kernel's batch callback raises when the lease is paused or the worker is stopping, aborting the kernel at the batch boundary** (`on_batch` in `match_features.py`).

## Pragmas

- The PLC2701'd `pycolmap._core` imports are the same historical shape as `set_random_seed` (`deterministic_seed` in the parent `AGENTS.md`): the pinned pycolmap 4.0.4 exports the `_core` module's public names at its public surface. The private paths are therefore not a necessity.
- The `pyright: ignore`s on those imports, `Database.open`, and `Reconstruction.write_text` exist because the upstream stub declares path parameters as unparameterized `os.PathLike`.
- The inlier read has its own `pyright: ignore` because the stub types `TwoViewGeometry.inlier_matches` as `ndarray[tuple[M, Literal[2]], uint32]` with `M` never bound.

## See also

- `../AGENTS.md` — measured and upstream constraints for the reconstructor
