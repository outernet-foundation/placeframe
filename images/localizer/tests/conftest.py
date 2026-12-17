from os import environ

import pytest

# Provision the CODEGEN guard because src.main validates Settings and loads models at import
environ.setdefault("CODEGEN", "1")


@pytest.fixture(autouse=True)
def lift_codegen_guard() -> None:
    environ.pop("CODEGEN", None)
