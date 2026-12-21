"""Smoke-test the installed wheel of this repository before it is uploaded.

Run by cibuildwheel in a fresh environment holding the wheel and its
dependencies from PyPI. Each check runs in its own interpreter, so that an
earlier import cannot load a library the check is meant to load itself.
"""

import ctypes
import importlib.metadata
import pathlib
import re
import subprocess
import sys
import sysconfig
import tempfile

_LIBRARY = re.compile(r"^pxr/\.libs/(lib)?(Pxr|tbb)\w*(\.\d+)*\.(so|dylib|dll)(\.\d+)*$")
_PLUG_INFO = re.compile(r"^pxr/pluginfo/(\w+)/resources/plugInfo\.json$")
_MODULE = re.compile(r"^pxr/(\w+)/__init__\.py$")
_SCHEMA_CLASS = re.compile(r'^class (?:\w+ )?"(\w+)"', re.M)
_CMAKE_CONFIG = re.compile(r"/([\w-]+?)(?:-config|Config)\.cmake$")
_CMAKE_TARGET = re.compile(r"add_library\(([\w-]+::[\w-]+) ")
_PXR_H = re.compile(r"/include/(pxr/\w+/pxr\.h)$")


def load_library(path):
    """Open the library directly, as Plug does, with nothing preloaded."""
    ctypes.CDLL(path)


def load_plugin(name):
    from pxr import Plug

    plugin = Plug.Registry().GetPluginWithName(name)
    assert plugin is not None, f"Plug does not know the '{name}' plugin"
    plugin.Load()
    assert plugin.isLoaded, f"Plug could not load the '{name}' plugin"


def import_module(name, schema):
    __import__(f"pxr.{name}")
    if schema:
        from pxr import Usd

        for schema_name in _SCHEMA_CLASS.findall(pathlib.Path(schema).read_text()):
            assert not Usd.SchemaRegistry.GetTypeFromSchemaTypeName(schema_name).isUnknown, \
                f"the schema registry does not know '{schema_name}'"


def build_consumer(package, target, header):
    """Find, include and link the -dev package as a dependant's build would."""
    with tempfile.TemporaryDirectory() as tmp:
        source = pathlib.Path(tmp, "src")
        source.mkdir()
        (source / "consumer.cpp").write_text((f"#include <{header}>\n" if header else "") + "int main() { return 0; }\n")
        (source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.23)\nproject(consumer CXX)\n"
            f"find_package({package} REQUIRED CONFIG)\n"
            f"add_executable(consumer consumer.cpp)\ntarget_link_libraries(consumer PRIVATE {target})\n")
        build = pathlib.Path(tmp, "build")
        for command in (["cmake", "-S", str(source), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                         f"-DCMAKE_PREFIX_PATH={sysconfig.get_paths()['platlib']}"],
                        ["cmake", "--build", str(build), "--config", "Release"]):
            result = subprocess.run(command, capture_output=True, text=True)
            if result.returncode:
                raise SystemExit((result.stdout + result.stderr).strip())


def _checks(dist):
    paths = {f.as_posix(): str(f.locate()) for f in importlib.metadata.files(dist)}
    if dist.endswith("-dev"):
        configs = [m.group(1) for p in paths for m in [_CMAKE_CONFIG.search(p)] if m]
        targets = [t for p in paths if re.search(r"[Tt]argets\.cmake$", p)
                   for t in _CMAKE_TARGET.findall(pathlib.Path(paths[p]).read_text())
                   if not t.startswith("Python::") and not t.split("::")[1].startswith("py")]
        headers = [m.group(1) for p in paths for m in [_PXR_H.search(p)] if m]
        if len(configs) != 1 or not targets:
            sys.exit(f"{dist}: expected one CMake package config and an exported target, found {configs} {targets}")
        return [("build_consumer", configs[0], targets[0], headers[0] if headers else "")]
    checks = []
    if sys.platform != "win32":
        checks += [("load_library", path) for p, path in sorted(paths.items()) if _LIBRARY.match(p)]
    checks += [("load_plugin", m.group(1)) for p in sorted(paths) for m in [_PLUG_INFO.match(p)] if m]
    schema = next((paths[p] for p in paths if p.endswith("/resources/generatedSchema.usda")), "")
    if not schema and any("schemaKind" in pathlib.Path(paths[p]).read_text() for p in paths if _PLUG_INFO.match(p)):
        sys.exit(f"{dist}: plugInfo.json declares schemas but the wheel has no generatedSchema.usda")
    checks += [("import_module", m.group(1), schema) for p in sorted(paths) for m in [_MODULE.match(p)] if m]
    return checks


def main():
    if len(sys.argv) > 2 and sys.argv[1] == "--dist":
        dist = sys.argv[2]
    else:
        project = pathlib.Path(__file__).resolve().parent.parent
        dist = re.search(r'^name = "([^"]+)"', (project / "pyproject.toml").read_text(), re.M).group(1)
    checks = _checks(dist)
    if not checks:
        sys.exit(f"{dist}: nothing to check; is the wheel installed?")
    failed = 0
    for check in checks:
        code = f"import sys; sys.path.insert(0, {str(pathlib.Path(__file__).parent)!r}); " \
               f"import testWheel; testWheel.{check[0]}(*{list(check[1:])!r})"
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        print(("ok    " if result.returncode == 0 else "FAIL  ") + f"{check[0]} {pathlib.Path(check[1]).name}")
        if result.returncode:
            failed += 1
            print("      " + (result.stderr.strip() or result.stdout.strip()).splitlines()[-1])
    sys.exit(f"{failed} of {len(checks)} checks failed" if failed else 0)


if __name__ == "__main__":
    main()
