from __future__ import annotations

from pathlib import Path

import pytest

from nucleant_bootstraps import BootstrapError, get_bootstrap, register_bootstrap
from nucleant_bootstraps.bootstraps.nucleantui import ANDROID_TEMPLATE_FILES, NucleantUIBootstrap
from nucleant_bootstraps.bootstraps.nucleantui.gradle_build_files import _template_version
from nucleant_bootstraps.bootstraps.nucleantui.swift_config import (
    GENERATED_MARKER,
    is_foreign_package,
    load_swift_config,
)
from nucleant_bootstraps.tools import resolve_module_name, swift_identifier


class Config:
    name = "app"
    app_name = "App"
    bootstrap = "nucleantui"
    android = None
    apple = None
    python_enabled = False
    data: dict = {"swift": {"env": {"NUCLEANT_ANDROID_USE_AHARDWAREBUFFER": "1"}}}


class Delegate:
    working_dir = Path("/nonexistent")
    swift_executable = "swift"
    swift_env: dict = {}


def test_registry():
    assert isinstance(get_bootstrap("nucleantui", Config(), Delegate()), NucleantUIBootstrap)
    with pytest.raises(BootstrapError, match="not a bootstrap"):
        get_bootstrap("kivy", Config(), Delegate())
    register_bootstrap("custom", lambda c, d: "custom-bootstrap")  # type: ignore[arg-type,return-value]
    assert get_bootstrap("custom", Config(), Delegate()) == "custom-bootstrap"


def test_bootstrap_exposes_target_and_env():
    b = get_bootstrap("nucleantui", Config(), Delegate())
    assert b.app_target() == "App"
    assert b.build_env() == {"NUCLEANT_ANDROID_USE_AHARDWAREBUFFER": "1"}


def test_templates_carry_a_version():
    for name, content in ANDROID_TEMPLATE_FILES.items():
        assert _template_version(content) == 1, name


def test_foreign_package_detection(tmp_path: Path):
    assert not is_foreign_package(tmp_path)  # no manifest
    (tmp_path / "Package.swift").write_text(f"// {GENERATED_MARKER}\n")
    assert not is_foreign_package(tmp_path)
    (tmp_path / "Package.swift").write_text("// ksproject:generated-main-swift-package\n")
    assert not is_foreign_package(tmp_path)
    (tmp_path / "Package.swift").write_text("// hand written\n")
    assert is_foreign_package(tmp_path)


def test_swift_config_defaults(tmp_path: Path):
    swift = load_swift_config(tmp_path, {}, "My App")
    assert swift.target == "MyApp"
    assert swift.entry is None and not swift.has_app
    assert swift.android_package == tmp_path.resolve() / "project_dist/gradle/swift"
    assert swift.root_package == tmp_path.resolve()
    assert swift.root_identity == tmp_path.name.lower()


def test_names():
    assert resolve_module_name("My-App.x") == "my_app_x"
    assert swift_identifier("my-app") == "MyApp"
    assert swift_identifier("NucleantAppTest") == "NucleantAppTest"
    assert swift_identifier("2048") == "App2048"


def test_gradle_compiles_every_swift_packages_android_java(tmp_path: Path):
    from enum import StrEnum

    from nucleant_bootstraps.bootstraps.nucleantui.gradle_build_files import GradleBuildFiles

    class Arch(StrEnum):
        X86_64 = "x86_64"

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    GradleBuildFiles.write_app_build_gradle(
        project_dir=tmp_path,
        app_dir=app_dir,
        package_name="org.example.app",
        archs=[Arch.X86_64],
        compile_sdk=36,
        min_sdk=28,
        target_sdk=36,
        swift_main=tmp_path / "swift",
    )
    build = (app_dir / "build.gradle.kts").read_text()

    # Every package's Android/java, staged from the packages SwiftPM resolved...
    assert 'val nucleantJavaDir = layout.buildDirectory.dir("generated/packageJava")' in build
    assert "workspace-state.json" in build
    assert 'tasks.register<Sync>("stagePackageJava")' in build
    assert 'File(it, "Android/java")' in build
    # ...compiled with the app, after it is staged.
    assert "java.srcDir(nucleantJavaDir)" in build
    assert "dependsOn(buildSwiftAll, stagePackageJava)" in build
    # Not one package's Java found by a guess at generation time.
    assert "{nucleant_java_dir}" not in build
    assert "checkouts/NucleantApplication/Android/java" not in build


# ---------------------------------------------------------------------------
# Python (nucleant.toml [python] enabled = true)
# ---------------------------------------------------------------------------


def _app_build_gradle(tmp_path: Path, **python) -> str:
    from enum import StrEnum

    from nucleant_bootstraps.bootstraps.nucleantui.gradle_build_files import GradleBuildFiles

    class Arch(StrEnum):
        ARM64_V8A = "arm64-v8a"
        X86_64 = "x86_64"

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    GradleBuildFiles.write_app_build_gradle(
        project_dir=tmp_path,
        app_dir=app_dir,
        package_name="org.example.app",
        archs=[Arch.ARM64_V8A, Arch.X86_64],
        compile_sdk=36,
        min_sdk=28,
        target_sdk=36,
        swift_main=tmp_path / "swift",
        **python,
    )
    return (app_dir / "build.gradle.kts").read_text()


def test_gradle_without_python_has_no_python(tmp_path: Path):
    build = _app_build_gradle(tmp_path)
    for python_only in ("pythonLibsDir", "pythonSwiftArguments", "zipPython", "nucleant_python"):
        assert python_only not in build


def test_gradle_hands_swift_build_the_python_library(tmp_path: Path):
    build = _app_build_gradle(
        tmp_path, python_enabled=True, python_version="3.13", uv_python="3.13.8", app_module="app"
    )

    # Where libpython is, and the arguments that give it to `swift build`...
    assert 'val pythonLibsDir = rootProject.file("python/lib")' in build
    assert 'listOf("-Xlinker", "-L" + File(pythonLibsDir, abi).absolutePath)' in build
    # ...on every ABI's build, after its own arguments.
    assert '"--disable-index-store"\n        )\n' in build
    assert "        args(pythonSwiftArguments(abi))\n" in build
    # Declared before the android block that reads it: a .kts script
    # initializes its top-level vals in source order.
    assert build.index("val pythonLibsDir") < build.index("\nandroid {\n")
    assert build.index("val generatedPythonResDir") < build.index("\nandroid {\n")

    # libpython ships as a native library, the Python home as one raw resource.
    assert "jniLibs.srcDir(pythonLibsDir)" in build
    assert "res.srcDir(generatedPythonResDir)" in build
    assert 'archiveFileName.set("nucleant_python.zip")' in build
    assert 'destinationDirectory.set(File(generatedPythonResDir, "raw"))' in build
    # The standard library as a regular prefix; per-ABI parts under their ABI.
    assert 'into("lib/python3.13")' in build
    assert 'into("lib-dynload/$abi")' in build
    assert 'into("site_packages/$abi")' in build
    assert 'val pythonAbis = listOf("arm64-v8a", "x86_64")' in build
    # Byte-compiled with the Python the app bundles.
    assert '"--python", "3.13.8"' in build
    assert 'protectedPackage.set("app")' in build


def test_main_activity_unpacks_python_only_with_python(tmp_path: Path):
    from nucleant_bootstraps.bootstraps.nucleantui.gradle_build_files import GradleBuildFiles

    plain = tmp_path / "plain"
    GradleBuildFiles.write_main_activity(plain, "org.example.app")
    activity = (plain / "java/org/example/app/MainActivity.java").read_text()
    assert "AppMain.nucleantRunMain(appPath)" in activity
    assert "python" not in activity.lower()

    bundled = tmp_path / "python"
    GradleBuildFiles.write_main_activity(
        bundled, "org.example.app", python_abis=["arm64-v8a", "x86_64"], python_version="3.14"
    )
    activity = (bundled / "java/org/example/app/MainActivity.java").read_text()
    assert activity.startswith("package org.example.app;\n")
    assert 'Arrays.asList("arm64-v8a", "x86_64")' in activity
    assert "R.raw.nucleant_python" in activity
    # The device's ABI of each per-ABI part, into the prefix.
    assert '"lib/python3.14/lib-dynload/" + name.substring(dynload.length())' in activity
    assert '"site_packages/" + name.substring(packages.length())' in activity
    # Unpacked before the app starts.
    assert activity.index("pythonUnpack.join()") < activity.index("AppMain.nucleantRunMain(appPath)")
    assert "__" not in activity  # every placeholder filled in


def test_copy_pure_python_leaves_out_tests_and_binaries(tmp_path: Path):
    from nucleant_bootstraps.bootstraps.nucleantui.gradle_builder import _copy_pure_python

    src = tmp_path / "python3.13"
    for rel in (
        "os.py", "json/__init__.py", "test/test_os.py", "json/tests/test_x.py",
        "lib-dynload/_struct.so", "__pycache__/os.cpython-313.pyc", "_sysconfigdata__android.py",
    ):
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text("")
    dst = tmp_path / "stdlib"
    _copy_pure_python(src, dst)
    assert sorted(p.relative_to(dst).as_posix() for p in dst.rglob("*") if p.is_file()) == [
        "_sysconfigdata__android.py", "json/__init__.py", "os.py",
    ]


def test_xcode_python_phases_install_a_regular_prefix():
    from nucleant_bootstraps.python.xcode_python_target import (
        install_py_modules_script,
        sign_python_binary_script,
    )

    install = install_py_modules_script(uv_python="3.14.2", py_version="3.14")
    # iOS: the bundle; macOS: its Resources. Both python/lib/python3.X.
    assert 'PY_STDLIB="$CODESIGNING_FOLDER_PATH/python/lib/python3.14"' in install
    assert (
        'PY_STDLIB="$BUILT_PRODUCTS_DIR/$UNLOCALIZED_RESOURCES_FOLDER_PATH/python/lib/python3.14"'
        in install
    )
    assert "Python.xcframework/lib/python3.14/" in install
    assert "Versions/3.14/lib/python3.14/" in install
    assert "uv run --no-project --python 3.14.2 python -m compileall" in install
    assert "__PY_" not in install

    sign = sign_python_binary_script("3.14")
    assert 'find "$CODESIGNING_FOLDER_PATH/python/lib/python3.14/lib-dynload" -name "*.so"' in sign
    assert 'install_dylib python/lib/python3.14/lib-dynload/ "$FULL_EXT"' in sign
    assert "__PY_" not in sign
