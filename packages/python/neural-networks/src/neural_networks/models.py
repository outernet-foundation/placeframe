import sys
from os import environ
from pathlib import Path
from typing import Any, Mapping, Protocol, cast

import torch
from lightglue import ALIKED, LightGlue  # type: ignore
from numpy import float32
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from sklearn.decomposition import _pca  # type: ignore  # noqa: PLC2701 — no public API for IncrementalPCA internals
from torch import Tensor, from_numpy  # type: ignore
from torch.hub import get_dir
from torch.nn import Module

environ["DB_ROOT"] = ""  # required by dirtorch
from dirtorch.extract_features import load_model  # type: ignore
from dirtorch.utils.common import whiten_features  # type: ignore

# DIR's checkpoint (loaded in load_DIR below) is a pickled dict holding a live sklearn PCA object, not a
# pure state-dict. That object was pickled against the module path `sklearn.decomposition.pca`, which
# sklearn 0.24 made private by renaming it to `sklearn.decomposition._pca`. Unpickling resolves each class
# by its stored `module.qualname`, so on modern sklearn the load raises ModuleNotFoundError on the old path
# unless that path still resolves to something. Aliasing the private module back under the old name in
# sys.modules — before any load_DIR call runs — is what lets the pickle find the PCA class. That same
# pickled PCA object is also why load_DIR needs weights_only=False (see the comment there). Pattern lifted
# from Hierarchical-Localization.
sys.modules["sklearn.decomposition.pca"] = _pca

MODEL_NAME = "Resnet-101-AP-GeM"
MODEL_URL = "https://github.com/outernet-foundation/placeframe/releases/download/assets-v1/Resnet-101-AP-GeM.pt"
WHITEN_NAME = "Landmarks_clean"
WHITENP = 0.25
WHITENV = None
WHITENM = 1.0


def _freeze[M: Module](module: M) -> M:
    # Mark every parameter as not requiring grad. With this, forward passes produce tensors with
    # requires_grad=False regardless of the ambient grad-mode flag — which matters because
    # torch.set_grad_enabled / no_grad / inference_mode are all thread-local, and these models are
    # invoked from asyncio executor threads where the main-thread flag does not apply.
    for p in module.parameters():
        p.requires_grad_(False)
    return module


class _DIRNet(Protocol):
    preprocess: Mapping[str, Any]
    pca: Mapping[str, Any]

    def __call__(self, image: Tensor) -> Tensor: ...


class DIR(Module):
    def __init__(self) -> None:
        super().__init__()  # type: ignore

        checkpoint = Path(get_dir(), "dirtorch", MODEL_NAME + ".pt")
        if not checkpoint.exists():
            checkpoint.parent.mkdir(exist_ok=True, parents=True)
            print(f"Downloading DIR model from {MODEL_URL}")
            torch.hub.download_url_to_file(MODEL_URL, str(checkpoint))

        self.net = cast(_DIRNet, load_model(checkpoint, False))  # first load on CPU
        assert WHITEN_NAME in self.net.pca

    def forward(self, data: Mapping[str, Any]) -> Mapping[str, Any]:
        image = data["image"]
        assert image.shape[1] == 3
        image = image - image.new_tensor(self.net.preprocess["mean"])[:, None, None]
        image = image / image.new_tensor(self.net.preprocess["std"])[:, None, None]

        return {
            "global_descriptor": from_numpy(
                cast(
                    NDArray[float32],
                    whiten_features(
                        self.net(image).unsqueeze(0).detach().cpu().numpy(),
                        self.net.pca[WHITEN_NAME],
                        whitenp=WHITENP,
                        whitenv=WHITENV,
                        whitenm=WHITENM,
                    ),
                )
            ).to(image.device)
        }


def load_DIR(device: str = "cpu"):
    _orig_load = torch.load  # type: ignore

    # PyTorch 2.6 flipped torch.load's default to weights_only=True, which only unpickles tensors and plain
    # containers and rejects arbitrary classes. DIR's checkpoint is not a pure state-dict — it is a pickled
    # dict carrying a live sklearn PCA object (the same object the module-level
    # sys.modules["sklearn.decomposition.pca"] alias exists to make resolvable), so it loads only with
    # weights_only=False. dirtorch's load_model calls torch.load with no weights_only argument
    # (vendored/dirtorch/utils/common.py:121), so the only way to force legacy behavior through it is to
    # monkey-patch torch.load for the duration of the load and restore it after.
    # see: https://dev-discuss.pytorch.org/t/bc-breaking-change-torch-load-is-being-flipped-to-use-weights-only-true-by-default-in-the-nightlies-after-137602/2573
    def _load_legacy(*args, **kwargs):  # type: ignore
        kwargs.setdefault("weights_only", False)  # type: ignore
        return _orig_load(*args, **kwargs)  # type: ignore

    torch.load = _load_legacy
    dir: DIR = DIR().to(device).eval()
    torch.load = _orig_load

    return _freeze(dir)


class AlikedModel(Protocol):
    @property
    def dkd(self) -> "AlikedDkd": ...


class AlikedDkd(Protocol):
    n_limit: int


def load_aliked(
    nms_radius: int | None = None,
    detection_threshold: float | None = None,
    max_num_keypoints: int | None = None,
    device: str = "cpu",
) -> AlikedModel:
    conf: dict[str, Any] = {}
    if nms_radius is not None:
        conf["nms_radius"] = nms_radius
    if detection_threshold is not None:
        conf["detection_threshold"] = detection_threshold
    if max_num_keypoints is not None:
        conf["max_num_keypoints"] = max_num_keypoints

    return _freeze(ALIKED(**conf).eval().to(device))


def load_lightglue(device: str = "cpu"):
    # width_confidence=-1 disables point pruning. cvg/LightGlue's prune mask is per-batch-element
    # but applied via `keep = torch.where(mask)[1]; desc.index_select(1, keep)` — a flat column
    # index list applied uniformly across the batch dim. With B>1, per-element prune decisions
    # collapse and matches corrupt silently. Both the localizer and reconstructor batch through
    # `pad_sequence`, so width pruning must stay off here. cvg/LightGlue itself disables it under
    # compile (`do_point_pruning = width_confidence > 0 and not do_compile`) for the same reason.
    #
    # depth_confidence=0.95 enables early stopping. Batch-compatible: the stop signal reduces all
    # batch elements + all keypoints to a single scalar ratio, so the layer loop breaks uniformly.
    # mp=True enables mixed-precision autocast. Together these two flags account for ~40% matching
    # latency reduction over the all-off baseline on Ampere+ GPUs, with no match-count drift.
    #
    # The "un-batch + width pruning" alternative (call LightGlue per pair with batch_size=1 and
    # width_confidence=0.99) was measured and rejected:
    # - Reconstructor (3,304 pairs, B=16→1): ~20% slower. Per-pair savings can't recoup the
    #   16× CUDA-launch overhead at large N.
    # - Localizer (12 pairs, B=12→1): a single-query benchmark suggested 5% faster, but a 30-frame
    #   sweep over the same map flipped to mean +8 ms slower (V3 won 10/29 frames, lost 18/29).
    #   V3 wins on hard queries (V2 matching > ~170 ms — V2 is bottlenecked by the hardest pair
    #   in the batch holding back depth-stop) and loses on easy queries (V2 matching < ~130 ms —
    #   V2's depth-stop fires fast and the call overhead dominates the savings). Most queries are
    #   in the easy regime, so V3 loses on average. The single-query test happened to land in the
    #   V3-wins zone.
    #
    # Adopting V3 only on the localizer would also require a per-service config split
    # (`load_lightglue` and the matcher's batch_size) plus a runtime invariant check pairing
    # `width_confidence > 0` with `batch_size == 1` to prevent silent corruption.
    #
    # If the localizer's query distribution shifts toward harder regimes (sparse features, motion
    # blur, large viewpoint deltas), V3 may become net-positive — re-sweep before adopting.
    return _freeze(LightGlue(features="aliked", width_confidence=-1, depth_confidence=0.95, mp=True).eval().to(device))
