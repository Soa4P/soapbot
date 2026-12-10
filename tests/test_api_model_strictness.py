"""Every request model in ``soapbot.api`` rejects undeclared fields.

``extra='ignore'`` is pydantic's default and it is the wrong default at a boundary:
``{"role": "owner"}`` on a login body is silently discarded rather than rejected. The
handlers today read model attributes only, so that field has no effect — but "ignored"
and "accepted" must not look the same to a client, and a future handler that reads
``payload.__dict__`` would inherit the surprise.

This is a gate rather than a comment because the fix is one line per class and the
failure is invisible: a new model with the default config works exactly as intended
until someone puts a privilege-shaped field in a request body.

The one exception is named here with its reason, not by loosening the rule.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import pytest
from pydantic import BaseModel

import soapbot.api

#: Models that deliberately accept unknown keys, with the reason.
ALLOW_EXTRA = {
    "AdapterEntry": (
        "adapter options are a pass-through bag: the panel may send keys this version "
        "does not know yet, and the writer validates them against the adapter schema"
    ),
}


def _api_models() -> list[tuple[str, type[BaseModel]]]:
    found: list[tuple[str, type[BaseModel]]] = []
    for info in pkgutil.iter_modules(soapbot.api.__path__):
        module = importlib.import_module(f"soapbot.api.{info.name}")
        for name, obj in vars(module).items():
            if (
                inspect.isclass(obj)
                and issubclass(obj, BaseModel)
                and obj is not BaseModel
                and obj.__module__ == module.__name__
            ):
                found.append((name, obj))
    return found


def test_the_scan_finds_the_request_models() -> None:
    """A gate that scans nothing passes for the wrong reason."""
    found = _api_models()
    assert len(found) >= 20, f"only found {len(found)} models; the scan is broken"


@pytest.mark.parametrize("name,model", _api_models(), ids=lambda value: getattr(value, "__name__", str(value)))
def test_every_api_model_forbids_unknown_fields(name: str, model: type[BaseModel]) -> None:
    if name in ALLOW_EXTRA:
        # An allowlisted model must still say *what* it allows; a missing config would
        # make the entry a silent licence rather than a documented exception.
        assert model.model_config.get("extra") == "allow", (
            f"{name} is allowlisted for unknown keys but does not set extra='allow'"
        )
        return

    extra = model.model_config.get("extra")
    assert extra == "forbid", (
        f"{name} uses extra={extra!r}; add model_config = ConfigDict(extra='forbid') "
        "or add it to ALLOW_EXTRA with the reason"
    )
