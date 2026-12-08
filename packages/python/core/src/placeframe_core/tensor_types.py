from __future__ import annotations

from typing import TYPE_CHECKING

import torch

if TYPE_CHECKING:

    class TT[*Shape](torch.Tensor): ...

else:

    class TT:
        def __class_getitem__(cls, _params: object) -> type[torch.Tensor]:
            return torch.Tensor
