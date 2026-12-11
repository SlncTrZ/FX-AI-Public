"""Load an independently approved public Strategy Package into V3.

Trusted startup-only code execution, NOT a Python sandbox. No folder discovery
can authorize code; callers supply independent package pins from a reviewed
release. The verified bytes are executed directly, never imported from a
mutable package directory. Private LAB approvals remain on their existing path.
"""
from __future__ import annotations

from dataclasses import dataclass
import inspect
import sys
from types import ModuleType
from typing import Any, Mapping
from uuid import uuid4

from pydantic import BaseModel, ValidationError
from forex_ai.strategy.package_manifest import PackageDescriptor, VerifiedPackage, _yaml
from forex_ai.strategy.v3.base import BaseStrategy, PluginMetadata


class PackageLoadError(ValueError):
    pass


@dataclass(frozen=True)
class RegisteredPackage:
    descriptor: PackageDescriptor
    plugin: type[BaseStrategy]
    preset_bytes: bytes
    module_names: tuple[str, ...]

    def original_parameters(self) -> dict[str, Any]:
        """Return a fresh typed JSON-safe copy; never mutate the sealed preset."""
        try:
            raw = _yaml(self.preset_bytes)["parameters"]
            return self.plugin.metadata.parameter_model.model_validate(raw).model_dump(mode="json")
        except (ValidationError, ValueError, TypeError, KeyError) as exc:
            raise PackageLoadError("PACKAGE_PRESET_INVALID") from exc

    def shadow_instance_spec(self) -> dict[str, Any]:
        """Plan a pinned original-preset SHADOW instance; does not save config."""
        desc = self.descriptor
        return {
            "strategy_type": desc.strategy_id, "version": desc.version,
            "package_fingerprint": desc.fingerprint, "run_mode": "shadow",
            "symbols": [desc.instrument], "parameters": self.original_parameters(),
        }

    def validate_original(self, raw: Mapping[str, Any]) -> BaseModel:
        try:
            typed = self.plugin.metadata.parameter_model.model_validate(dict(raw))
        except (ValidationError, ValueError, TypeError) as exc:
            raise PackageLoadError("PACKAGE_PARAMETERS_INVALID") from exc
        if typed.model_dump(mode="json") != self.original_parameters():
            raise PackageLoadError("PACKAGE_PRESET_MISMATCH")
        return typed


def discard_package_modules(names: tuple[str, ...]) -> None:
    for name in reversed(names):
        sys.modules.pop(name, None)


def load_verified_package(verified: VerifiedPackage) -> RegisteredPackage:
    """Execute only the two approved source files from verified bytes.

    A package may use reviewed shared release libraries via absolute imports.
    No arbitrary package directory is put on sys.path; local imports can resolve
    only the verified parameters module. Release dependency integrity and
    evidence qualification are separate acceptance gates.
    """
    desc = verified.descriptor
    if not desc.approved:
        raise PackageLoadError("PACKAGE_NOT_APPROVED")
    prefix = f"_fxai_pkg_{desc.fingerprint}_{uuid4().hex}"
    names = (prefix, prefix + ".parameters", prefix + ".strategy")
    parent = ModuleType(prefix)
    parent.__package__ = prefix
    parent.__path__ = []
    sys.modules[prefix] = parent
    try:
        for suffix, name in zip(("parameters", "strategy"), names[1:]):
            mod = ModuleType(name)
            mod.__package__ = prefix
            mod.__file__ = f"<verified-package:{desc.fingerprint}/{suffix}.py>"
            sys.modules[name] = mod
            setattr(parent, suffix, mod)
            exec(compile(verified.contents[suffix + ".py"], mod.__file__, "exec"),
                 mod.__dict__)
        strategy = sys.modules[names[2]]
        classes = [
            obj for obj in vars(strategy).values()
            if inspect.isclass(obj) and obj.__module__ == names[2]
            and issubclass(obj, BaseStrategy) and obj is not BaseStrategy
            and not inspect.isabstract(obj)
            and isinstance(getattr(obj, "metadata", None), PluginMetadata)
        ]
        if len(classes) != 1:
            raise PackageLoadError("PACKAGE_PLUGIN_CLASS_CONTRACT")
        plugin = classes[0]
        meta = plugin.metadata
        if (meta.strategy_id != desc.strategy_id or meta.version != desc.version
                or meta.symbols != (desc.instrument,)
                or meta.signal_clock != desc.signal_clock):
            raise PackageLoadError("PACKAGE_METADATA_MISMATCH")
        if meta.lab_certification_id is not None:
            raise PackageLoadError("PACKAGE_PRIVATE_LAB_AUTHORITY_FORBIDDEN")
        if (meta.parameter_model.__module__ != names[1]
                or meta.parameter_model.model_config.get("extra") != "forbid"):
            raise PackageLoadError("PACKAGE_PARAMETER_SCHEMA_CONTRACT")
        result = RegisteredPackage(desc, plugin, verified.contents["config.yaml"], names)
        preset = result.original_parameters()
        if preset.get("decision_timeframe") != desc.decision_timeframe:
            raise PackageLoadError("PACKAGE_PRESET_SCOPE_MISMATCH")
        return result
    except PackageLoadError:
        discard_package_modules(names)
        raise
    except Exception as exc:
        discard_package_modules(names)
        raise PackageLoadError("PACKAGE_IMPORT_FAILED") from exc
