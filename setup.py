"""Reject orphan build modules before wheel publication."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist
from setuptools.errors import SetupError


def assert_public_build_has_no_private_sources() -> None:
    """Fail closed for both wheels and source distributions."""
    private_dir = Path(__file__).parent / "src/forex_ai/strategy/v3/plugins/mei_quant_lab"
    if private_dir.exists():
        raise SetupError("PRIVATE_PLUGIN_IN_PUBLIC_BUILD: use an external plugin root")


class ProtectedSDist(sdist):
    def run(self):
        assert_public_build_has_no_private_sources()
        super().run()


class SourceOnlyBuild(build_py):
    """Do not let cached build output resurrect removed Python modules."""

    def run(self):
        assert_public_build_has_no_private_sources()
        source_modules = {
            Path(self.get_module_outfile(self.build_lib, package.split("."), module)).resolve()
            for package, module, _ in self.find_all_modules()
        }
        build_root = Path(self.build_lib)
        orphans = sorted(
            str(path.relative_to(build_root))
            for path in build_root.rglob("*.py")
            if path.resolve() not in source_modules
        )
        if orphans:
            raise SetupError("STALE_BUILD_MODULE: use a fresh build directory: " + ", ".join(orphans))
        super().run()


setup(cmdclass={"build_py": SourceOnlyBuild, "sdist": ProtectedSDist})
