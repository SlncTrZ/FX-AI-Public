"""Package-only Strategy catalog: reviewed pins, verified bytes, one identity per ID.

Wing: strategy | Topic: registry | Updated: 2026-11-25 13:54

The catalog is built exclusively from ``deploy/strategy-package-pins.json`` plus
packages whose complete byte inventory matches the pinned ``manifest.yaml``
SHA-256. There is no source-tree plugin scan, no private-plugin manifest, and no
built-in ID table: a strategy exists only as a self-contained package.

Registration is startup-only code execution inside a trusted release root; it is
not a sandbox and it grants no trade authority. Instance run mode, certification
and financial policy stay outside this module.
"""
from __future__ import annotations

import inspect
from pathlib import Path
from threading import RLock
from typing import Dict, List, Mapping, Tuple, Type

from pydantic import BaseModel, ValidationError

from forex_ai.strategy.contracts import StrategyConfig
from forex_ai.strategy.package_manifest import PackageManifestError, verify_package
from forex_ai.strategy.v3.base import BaseStrategy, PluginMetadata
from forex_ai.strategy.v3.package_loader import (
    PackageLoadError, RegisteredPackage, discard_package_modules, load_verified_package,
)


class StrategyRegistryError(RuntimeError):
    """Raised on registration conflict or resolution failure."""

    pass


class StrategyRegistry:
    """Thread-safe catalog of verified strategy packages."""

    def __init__(self) -> None:
        # Key: (strategy_id, version)
        self._plugins: Dict[Tuple[str, str], Type[BaseStrategy]] = {}
        # Key: strategy_id -> registered version (one identity per ID)
        self._canonical_version: Dict[str, str] = {}
        self._packages: Dict[str, RegisteredPackage] = {}
        self._catalog_failures: Dict[str, str] = {}
        self._catalog_lock = RLock()
        self._catalog_root: Path | None = None
        self._catalog_fingerprint: str | None = None

    def register(self, plugin_cls: Type[BaseStrategy]) -> None:
        """Register a package strategy class that already passed byte verification."""
        if not inspect.isclass(plugin_cls) or not issubclass(plugin_cls, BaseStrategy):
            raise StrategyRegistryError(f"Plugin must be a subclass of BaseStrategy: {plugin_cls}")

        meta: PluginMetadata | None = getattr(plugin_cls, "metadata", None)
        if meta is None or not isinstance(meta, PluginMetadata):
            raise StrategyRegistryError(f"Plugin {plugin_cls.__name__} missing @register_strategy metadata")

        installed = self._packages.get(meta.strategy_id)
        if installed is not None and plugin_cls is not installed.plugin:
            raise StrategyRegistryError("PACKAGE_ID_CONFLICT")
        registered_version = self._canonical_version.get(meta.strategy_id)
        if registered_version is not None and registered_version != meta.version:
            raise StrategyRegistryError("STRATEGY_DUPLICATE_IDENTITY")
        key = (meta.strategy_id, meta.version)
        if key in self._plugins:
            existing = self._plugins[key]
            if existing is not plugin_cls:
                raise StrategyRegistryError(
                    f"STRATEGY_DUPLICATE_REGISTRATION: {meta.strategy_id} v{meta.version} "
                    f"already registered by {existing.__name__}"
                )
            return

        self._plugins[key] = plugin_cls
        self._canonical_version[meta.strategy_id] = meta.version

    def get_plugin(self, strategy_id: str, version: str | None = None) -> Type[BaseStrategy]:
        """Fetch plugin class by strategy_id and optional version (defaults to the pinned version)."""
        sid = strategy_id.strip()
        ver = version.strip() if version else self._canonical_version.get(sid)
        if not ver:
            raise StrategyRegistryError(f"STRATEGY_TYPE_NOT_FOUND: {sid}")
        key = (sid, ver)
        if key not in self._plugins:
            raise StrategyRegistryError(f"STRATEGY_VERSION_NOT_FOUND: {sid} v{ver}")
        return self._plugins[key]

    def get_metadata(self, strategy_id: str, version: str | None = None) -> PluginMetadata:
        """Fetch metadata for a registered package strategy."""
        return self.get_plugin(strategy_id, version).metadata

    def list_plugins(self) -> List[PluginMetadata]:
        """List metadata of every registered package strategy, sorted by identity."""
        return [self._plugins[k].metadata for k in sorted(self._plugins.keys())]

    def validate_parameters(self, strategy_id: str, raw_params: dict, version: str | None = None) -> BaseModel:
        """Validate raw dictionary parameters against the package's typed model."""
        meta = self.get_metadata(strategy_id, version)
        try:
            return meta.parameter_model.model_validate(raw_params)
        except ValidationError as exc:
            raise StrategyRegistryError(f"INVALID_STRATEGY_PARAMETERS for {strategy_id}: {exc}") from exc

    def discover_plugins(self, package_name: str | None = None) -> int:
        """Retired discovery hook: the catalog never scans the source tree.

        Kept as an explicit no-op so a caller cannot accidentally reintroduce
        folder-based code authority. Returns 0.
        """
        return 0

    def register_approved_packages(
        self, root: Path, pins: Mapping[str, str], *, dependency_root: Path | None = None,
    ) -> Tuple[RegisteredPackage, ...]:
        """Startup-only batch registration from independently reviewed pins.

        Keys are relative ``INSTRUMENT/TF_Name`` package directories. No unpinned
        folder is imported. The whole batch is verified before any registration is
        published; only duplicate package IDs or conflicting pins are rejected as
        reserved identities. This does not select an account, instance or TRADE
        mode.
        """
        if self._catalog_fingerprint is not None:
            raise StrategyRegistryError("PACKAGE_CATALOG_ALREADY_SEALED")
        verified = []
        seen = set()
        result = []
        loaded = []
        old_plugins = dict(self._plugins)
        old_versions = dict(self._canonical_version)
        old_packages = dict(self._packages)
        try:
            for relative, pin in sorted(pins.items()):
                path = Path(relative)
                if path.is_absolute() or len(path.parts) != 2 or ".." in path.parts:
                    raise StrategyRegistryError("PACKAGE_PATH_INVALID")
                snap = verify_package(root, Path(root).resolve() / path,
                                      approved_fingerprints=(pin,),
                                      dependency_root=dependency_root)
                desc = snap.descriptor
                if not desc.approved:
                    raise StrategyRegistryError("PACKAGE_NOT_APPROVED")
                if desc.strategy_id in seen:
                    raise StrategyRegistryError("PACKAGE_ID_CONFLICT")
                seen.add(desc.strategy_id)
                existing = self._packages.get(desc.strategy_id)
                if existing is not None:
                    if existing.descriptor.fingerprint != desc.fingerprint:
                        raise StrategyRegistryError("PACKAGE_ID_CONFLICT")
                    result.append(existing)
                else:
                    if any(sid == desc.strategy_id for sid, _ in self._plugins):
                        raise StrategyRegistryError("PACKAGE_ID_CONFLICT")
                    verified.append(snap)
            for snap in verified:
                loaded.append(load_verified_package(snap))
            for package in loaded:
                self.register(package.plugin)
                self._packages[package.descriptor.strategy_id] = package
            result.extend(loaded)
        except Exception as exc:
            self._plugins = old_plugins
            self._canonical_version = old_versions
            self._packages = old_packages
            for package in loaded:
                discard_package_modules(package.module_names)
            if isinstance(exc, StrategyRegistryError):
                raise
            if isinstance(exc, (PackageManifestError, PackageLoadError)):
                raise StrategyRegistryError(str(exc)) from exc
            raise StrategyRegistryError("PACKAGE_REGISTRATION_FAILED") from exc
        return tuple(sorted(result, key=lambda p: p.descriptor.strategy_id))

    def ensure_loaded(self, root: Path, *, strict: bool = False) -> str:
        """Load the catalog once per process from the reviewed pin index.

        Idempotent and safe to call on every config compile: normal config reload
        reuses the immutable catalog and does not rehash or import code on the
        market hot path. A different release root requires a fresh worker.

        Every package is verified against its own exact manifest pin before any
        code is imported; a package that fails verification never enters the
        catalog and is reported through :meth:`catalog_failures` so a config that
        needs it fails closed with ``PACKAGE_NOT_REGISTERED``. ``strict=True``
        (release construction) refuses to start when any pin is unverifiable.
        """
        from forex_ai.strategy.package_release import PackageReleaseError, read_reviewed_pin_index

        root = Path(root).resolve()
        with self._catalog_lock:
            if self._catalog_fingerprint is not None:
                if root != self._catalog_root:
                    raise StrategyRegistryError("PACKAGE_RELEASE_RESTART_REQUIRED")
                if strict and self._catalog_failures:
                    raise StrategyRegistryError(self._unverified_error())
                return self._catalog_fingerprint
            if self._packages:
                # Manually loaded development fixtures cannot be promoted to
                # the process catalog by matching a type name.
                raise StrategyRegistryError("PACKAGE_CATALOG_PRELOADED")
            try:
                index = read_reviewed_pin_index(root)
            except PackageReleaseError as exc:
                raise StrategyRegistryError(str(exc)) from exc
            if index is None:
                raise StrategyRegistryError("PACKAGE_PIN_INDEX_MISSING")
            failures = self._register_verified(index.root, index.pins, root)
            self._catalog_failures = failures
            self._catalog_root = root
            self._catalog_fingerprint = index.fingerprint
            if strict and failures:
                raise StrategyRegistryError(self._unverified_error())
            return index.fingerprint

    def _unverified_error(self) -> str:
        detail = ",".join(sorted(self._catalog_failures))
        return f"PACKAGE_PIN_UNVERIFIED:{detail}"

    def _register_verified(
        self, root: Path, pins: Mapping[str, str], dependency_root: Path,
    ) -> Dict[str, str]:
        """Verify each pinned package; publish only fully verified ones.

        Returns the ``relative path -> error code`` map of packages that could not
        be verified. No unverified package is imported or registered.
        """
        failures: Dict[str, str] = {}
        verified = []
        seen = set()
        for relative, pin in sorted(pins.items()):
            path = Path(relative)
            if path.is_absolute() or len(path.parts) != 2 or ".." in path.parts:
                failures[relative] = "PACKAGE_PATH_INVALID"
                continue
            try:
                snap = verify_package(root, Path(root).resolve() / path,
                                      approved_fingerprints=(pin,),
                                      dependency_root=dependency_root)
            except PackageManifestError as exc:
                failures[relative] = str(exc) or "PACKAGE_UNREADABLE"
                continue
            desc = snap.descriptor
            if not desc.approved:
                failures[relative] = "PACKAGE_NOT_APPROVED"
                continue
            if desc.strategy_id in seen:
                failures[relative] = "PACKAGE_ID_CONFLICT"
                continue
            seen.add(desc.strategy_id)
            existing = self._packages.get(desc.strategy_id)
            if existing is not None:
                if existing.descriptor.fingerprint != desc.fingerprint:
                    failures[relative] = "PACKAGE_ID_CONFLICT"
                continue
            if any(sid == desc.strategy_id for sid, _ in self._plugins):
                failures[relative] = "PACKAGE_ID_CONFLICT"
                continue
            verified.append(snap)
        loaded = []
        for snap in verified:
            relative = snap.descriptor.directory.relative_to(root).as_posix()
            try:
                package = load_verified_package(snap)
            except PackageLoadError as exc:
                failures[relative] = str(exc) or "PACKAGE_IMPORT_FAILED"
                continue
            try:
                self.register(package.plugin)
            except StrategyRegistryError as exc:
                discard_package_modules(package.module_names)
                failures[relative] = str(exc)
                continue
            self._packages[package.descriptor.strategy_id] = package
            loaded.append(package)
        return failures

    def catalog_failures(self) -> Mapping[str, str]:
        """Pinned packages that failed verification and are therefore unusable."""
        with self._catalog_lock:
            return dict(sorted(self._catalog_failures.items()))

    def load_release_packages(self, root: Path) -> str:
        """Compatibility entry point; the catalog identity is the reviewed pin index.

        Release-artifact sealing (``release_manifest.json``/``release_bundle.json``)
        is enforced by release construction and installation, not re-derived from
        this runtime catalog.
        """
        return self.ensure_loaded(root)

    def release_catalog(self) -> Tuple[RegisteredPackage, ...]:
        """Only package records from the process catalog."""
        with self._catalog_lock:
            if self._catalog_fingerprint is None:
                return ()
            return tuple(self._packages[k] for k in sorted(self._packages))

    @property
    def release_catalog_fingerprint(self) -> str | None:
        return self._catalog_fingerprint

    def registered_package(self, strategy_id: str) -> RegisteredPackage | None:
        return self._packages.get(strategy_id)

    def bound_package(self, config: StrategyConfig) -> RegisteredPackage:
        """Resolve the exact pinned package and frozen original preset."""
        package = self._packages.get(config.version.strategy_id)
        if package is None:
            raise StrategyRegistryError("PACKAGE_NOT_REGISTERED")
        desc = package.descriptor
        if (config.version.version != desc.version
                or config.package_fingerprint != desc.fingerprint
                or config.preset_fingerprint != desc.preset_fingerprint
                or config.symbols != (desc.instrument,)
                or config.parameters.get("decision_timeframe") != desc.decision_timeframe):
            raise StrategyRegistryError("PACKAGE_BINDING_MISMATCH")
        try:
            package.validate_original(config.parameters)
        except PackageLoadError as exc:
            raise StrategyRegistryError(str(exc)) from exc
        return package

    def clear(self) -> None:
        """Reset registry (for testing isolation)."""
        for package in self._packages.values():
            discard_package_modules(package.module_names)
        self._packages.clear()
        self._catalog_failures.clear()
        self._catalog_root = None
        self._catalog_fingerprint = None
        self._plugins.clear()
        self._canonical_version.clear()


# Global canonical singleton
REGISTRY = StrategyRegistry()
