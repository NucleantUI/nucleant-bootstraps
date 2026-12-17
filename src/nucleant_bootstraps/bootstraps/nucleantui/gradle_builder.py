"""Gradle project generation for the nucleantui bootstrap.

The generated app is a plain ``Activity`` — ``MainActivity``, a subclass of
NucleantApplication's ``org.nucleantui.NucleantActivity`` — hosting a
``SurfaceView``, plus a SwiftPM package (the Main Swift Package) that Gradle
cross-compiles for each ABI: app, framework and JNI bridge in one library.

Python is optional (nucleant.toml ``[python] enabled = true``). An app that
bundles it also gets CPython for Android staged beside the app module
(``_stage_python``): libpython with the app's native libraries, which is what
``swift build`` links the Python library from, and the standard library with
the project's packages as one zip the generated ``MainActivity`` unpacks.
"""

from __future__ import annotations

import glob
import shutil
from pathlib import Path

from ...bootstrap import GradleProjectDelegate
from ...config_models import AndroidProtocol, NucleantTomlProtocol
from .gradle_build_files import GradleBuildFiles
from .root_package import RootPackage, dump_root_package
from .swift_config import SwiftAppConfig, SwiftConfigError
from .swift_package_files import write_swift_package

TEMPLATES_DIR = Path(__file__).parent / "templates"


class NucleantUIGradleBuilder:

    delegate: GradleProjectDelegate
    android: AndroidProtocol

    def __init__(
        self,
        config: NucleantTomlProtocol,
        swift: SwiftAppConfig,
        delegate: GradleProjectDelegate,
    ) -> None:
        if config.android is None:
            raise ValueError("[android] is missing in nucleant.toml")
        self.config = config
        self.swift = swift
        self.delegate = delegate
        self.working_dir = delegate.working_dir
        self.android = config.android
        self.app_name = config.app_name
        self.package_name = self.android.package_name or f"org.nucleantui.{config.name}"
        self.archs = list(self.android.archs)

    # ------------------------------------------------------------------
    # Asset resolution
    # ------------------------------------------------------------------

    def _resolve_asset(self, name: str) -> Path:
        """A user-supplied asset (``[android] icon = "…"``) or the bundled default."""
        user_value: str | None = getattr(self.android, name, None)
        if user_value:
            p = Path(user_value).expanduser()
            return p if p.is_absolute() else self.working_dir / p
        for ext in ("png", "jpg", "gif", "json"):
            candidate = TEMPLATES_DIR / f"{name}.{ext}"
            if candidate.exists():
                return candidate
        raise FileNotFoundError(f"No template found for '{name}' in {TEMPLATES_DIR}")

    # ------------------------------------------------------------------
    # Generation
    # ------------------------------------------------------------------

    @property
    def dist_dir(self) -> Path:
        return self.working_dir / "project_dist" / "gradle"

    def generate(
        self,
        sdk_path: str,
        aar: bool = False,
        extra_gradle_dependencies: list[str] | None = None,
        extra_permissions: list[str] | None = None,
        python_prefixes: dict[str, Path] | None = None,
    ) -> Path:
        """``python_prefixes``: with Python enabled, the CPython for Android
        the CLI installed, as one prefix (``lib/``, ``include/``) per ABI."""
        android = self.android
        delegate = self.delegate
        swift = self.swift
        python_enabled = self.config.python_enabled
        dist_dir = self.dist_dir
        dist_dir.mkdir(parents=True, exist_ok=True)

        merged_deps = _merge_unique(
            list(android.gradle_dependencies), extra_gradle_dependencies or []
        )
        merged_perms = _merge_unique(list(android.permissions), extra_permissions or [])

        # Root Gradle files
        GradleBuildFiles.write_root_build_gradle(dist_dir, list(android.gradle_plugins))
        GradleBuildFiles.write_settings_gradle(dist_dir, self.app_name)
        GradleBuildFiles.write_gradle_properties(
            dist_dir,
            swift_path=delegate.swift_executable,
            swift_sdk=delegate.swift_android_sdk,
        )
        GradleBuildFiles.write_local_properties(dist_dir, sdk_path)

        # The app module must exist before `gradle wrapper` evaluates settings.
        app_dir = dist_dir / "app"
        app_dir.mkdir(parents=True, exist_ok=True)

        api = android.api or delegate.default_api_version
        min_sdk = android.min_api or 28

        # nucleant.toml [swift.env] plus whatever the CLI adds for every Swift
        # build (the CLI's values win: they describe the resolved toolchain).
        swift_env = {**swift.env_dict, **delegate.swift_env}

        # The project's Package.swift, as Gradle's `swift build` will see it.
        root = self._android_root_package(swift_env)

        # The Main Swift Package is written before the Gradle files that build
        # it, so a first `nucleant android run` needs no separate step.
        write_swift_package(swift.android_package, swift)

        # Python before the Gradle files too: `swift build` links libpython
        # from where this puts it.
        if python_enabled:
            self._stage_python(python_prefixes or {}, delegate.py_version)

        GradleBuildFiles.write_app_build_gradle(
            project_dir=self.working_dir,
            app_dir=app_dir,
            package_name=self.package_name,
            archs=self.archs,
            compile_sdk=api,
            min_sdk=min_sdk,
            target_sdk=api,
            ndk_version=delegate.ndk_version,
            ndk_path=delegate.ndk_path,
            aar=aar,
            gradle_dependencies=merged_deps,
            version_code=android.version_code,
            version_name=android.version_name,
            post_build=android.post_build,
            swift_main=swift.android_package,
            native_lib_dirs=_vendored_native_roots(root),
            swift_env=tuple(swift_env.items()),
            python_enabled=python_enabled,
            python_version=delegate.py_version if python_enabled else "3.13",
            byte_compile_python=android.byte_compile_python,
            uv_python=delegate.uv_py_version if python_enabled else None,
            app_module=self.config.name,
        )

        main_dir = app_dir / "src" / "main"
        main_dir.mkdir(parents=True, exist_ok=True)
        res_dir = main_dir / "res"
        GradleBuildFiles.write_icon(res_dir, self._resolve_asset("icon"))

        presplash_name, presplash_type = self._write_presplash(res_dir, merged_deps)

        GradleBuildFiles.write_android_manifest(
            main_dir,
            package_name=self.package_name,
            project_dir=self.working_dir,
            app_name=self.app_name,
            permissions=merged_perms,
            meta_data=android.meta_data,
            services=[],
            entrypoint=self.config.name,
            presplash_name=presplash_name,
            presplash_type=presplash_type,
            presplash_color=android.presplash_color or "#FFFFFF",
        )

        # NucleantActivity and NucleantSurfaceView ship with NucleantApplication
        # (compiled from its Android/java); only this app's subclass is generated.
        # With Python, that subclass also unpacks the Python home.
        GradleBuildFiles.write_main_activity(
            main_dir=main_dir,
            package_name=self.package_name,
            python_abis=[str(a) for a in self.archs] if python_enabled else None,
            python_version=delegate.py_version if python_enabled else "3.13",
        )

        # Services run Python entry points in a process of their own, on a
        # NucleantService that does not exist yet: bundling Python does not
        # bring them back.
        if android.services:
            print(
                "[nucleant] [[android.services]] are Python services, which a "
                "Nucleant app cannot run yet — skipping them."
            )

        # The wrapper last, now that the app module exists on disk.
        GradleBuildFiles.write_gradle_wrapper(dist_dir, delegate.java_path)

        self._copy_include_files()

        print(f"Gradle project generated at: {dist_dir}")
        print(f"  {swift.android_package} — the Main Swift Package, built per ABI by Gradle")
        print("  app/build/generated/jniLibs/<abi> — libNucleantMain.so, the Swift runtime")
        print("    and the vendored native libraries, staged at build time")
        if python_enabled:
            print("  python — CPython for Android: libpython per ABI, the standard library")
            print("  site_packages/<abi> — the project's Python packages")
        return dist_dir

    def _stage_python(self, prefixes: dict[str, Path], py_version: str) -> None:
        """CPython for Android, out of the prefixes the CLI installed, into
        ``project_dist/gradle/python`` — what the Gradle build packs:

        * ``lib/<abi>/`` — libpython and the libraries it loads (OpenSSL,
          SQLite, …). A jniLibs source, and the library search path of that
          ABI's ``swift build``;
        * ``lib-dynload/<abi>/`` — the standard library's extension modules;
        * ``stdlib/`` — the standard library itself, the same for every ABI
          but for each one's ``_sysconfigdata``.

        Staged once per Python version and set of ABIs; the stamp says which.
        """
        from .. import BootstrapError

        abis = [str(a) for a in self.archs]
        missing = [abi for abi in abis if abi not in prefixes]
        if missing:
            raise BootstrapError(
                "nucleant.toml enables [python], but no CPython for Android was "
                f"handed over for {', '.join(missing)}. Update nucleant-project: "
                "it installs CPython and passes it to the bootstrap."
            )

        python_dir = self.dist_dir / "python"
        stamp = python_dir / ".staged"
        wanted = f"{self.delegate.android_py_version} {' '.join(abis)}\n"
        if stamp.is_file() and stamp.read_text(encoding="utf-8") == wanted:
            return
        shutil.rmtree(python_dir, ignore_errors=True)

        library = f"libpython{py_version}.so"
        for abi in abis:
            prefix = Path(prefixes[abi])
            if not (prefix / "lib" / library).is_file():
                raise BootstrapError(f"No {library} for {abi} under {prefix / 'lib'}")

            lib_dir = python_dir / "lib" / abi
            lib_dir.mkdir(parents=True)
            for so_file in sorted((prefix / "lib").glob("lib*.so")):
                shutil.copy2(so_file, lib_dir / so_file.name)

            dynload_dir = python_dir / "lib-dynload" / abi
            dynload_dir.mkdir(parents=True)
            for so_file in sorted((prefix / f"lib/python{py_version}/lib-dynload").glob("*.so")):
                shutil.copy2(so_file, dynload_dir / so_file.name)

        stdlib = python_dir / "stdlib"
        _copy_pure_python(Path(prefixes[abis[0]]) / f"lib/python{py_version}", stdlib)
        # _sysconfigdata / _sysconfig_vars are per ABI (the file names carry
        # it, so they sit side by side), and the copy above has only the first
        # one's. Python 3.14 imports them at startup, through ctypes.
        for abi in abis[1:]:
            arch_stdlib = Path(prefixes[abi]) / f"lib/python{py_version}"
            for pattern in ("_sysconfigdata__*", "_sysconfig_vars__*"):
                for cfg_file in arch_stdlib.glob(pattern):
                    shutil.copy2(cfg_file, stdlib / cfg_file.name)

        stamp.write_text(wanted, encoding="utf-8")

    def _android_root_package(self, swift_env: dict[str, str]) -> RootPackage:
        """The root Package.swift evaluated with Gradle's environment, checked
        for the one thing the Android package needs from it: a library product
        named after ``[swift] target``."""
        swift = self.swift
        root = dump_root_package(
            swift,
            self.delegate.swift_executable,
            {**swift_env, "ANDROID_BUILD": "1"},
        )
        kind = root.products.get(swift.target)
        if kind != "library":
            found = f"a {kind} product" if kind else "no product"
            raise SwiftConfigError(
                f"{swift.root_manifest} has {found} named {swift.target!r} when "
                "ANDROID_BUILD is set. The Android package links the app as a "
                f"library, so declare it as one there:\n"
                f'    .library(name: "{swift.target}", targets: ["{swift.target}"])\n'
                f'    .target(name: "{swift.target}", ...)  // not .executableTarget\n'
                "under `ANDROID_BUILD` — the Package.swift `nucleant init` writes "
                "shows how."
            )
        return root

    def _write_presplash(
        self, res_dir: Path, merged_deps: list[str]
    ) -> tuple[str | None, str | None]:
        """Lottie first, else an image/gif (the bundled one by default)."""
        if self.android.presplash_lottie:
            asset_src = self._resolve_asset("presplash_lottie")
            raw_dir = res_dir / "raw"
            raw_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(asset_src, raw_dir / asset_src.name)
            merged_deps.append("com.airbnb.android:lottie:6.0.0")
            return asset_src.stem, "lottie"
        try:
            asset_src = self._resolve_asset("presplash")
        except FileNotFoundError:
            return None, None
        drawable_dir = res_dir / "drawable"
        drawable_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(asset_src, drawable_dir / asset_src.name)
        kind = "gif" if asset_src.suffix.lower() == ".gif" else "image"
        return asset_src.stem, kind

    def _copy_include_files(self) -> None:
        """``[android] include_files`` (google-services.json and friends)."""
        for dest_str, sources in self.android.include_files:
            target_dir = self.working_dir / "project_dist" / dest_str
            target_dir.mkdir(parents=True, exist_ok=True)

            for src_str in sources:
                if "*" in src_str or "?" in src_str:
                    if Path(src_str).is_absolute():
                        paths = [Path(p) for p in glob.glob(src_str)]
                    else:
                        paths = list(self.working_dir.glob(src_str))
                    if not paths:
                        print(f"[nucleant] Warning: no files matched include_files pattern: {src_str}")
                        continue
                else:
                    src_path = Path(src_str).expanduser()
                    if not src_path.is_absolute():
                        src_path = self.working_dir / src_path
                    if not src_path.exists():
                        print(f"[nucleant] Warning: include_files source not found: {src_path}")
                        continue
                    paths = [src_path]

                for path in paths:
                    if path.is_dir():
                        shutil.copytree(path, target_dir / path.name, dirs_exist_ok=True)
                    else:
                        shutil.copy2(path, target_dir / path.name)
                    print(f"[nucleant] Copied include_file: {path.name} -> {target_dir}")


def _copy_pure_python(src: Path, dst: Path) -> None:
    """The standard library without what an app does not ship: its tests,
    caches, and the extension modules (staged per ABI on their own)."""
    skipped = {"lib-dynload", "test", "tests", "__pycache__", "site-packages"}
    dst.mkdir(parents=True, exist_ok=True)
    for child in src.iterdir():
        if child.is_dir():
            if child.name not in skipped:
                _copy_pure_python(child, dst / child.name)
        elif child.suffix not in {".so", ".pyc"}:
            shutil.copy2(child, dst / child.name)


def _merge_unique(base: list[str], extra: list[str]) -> list[str]:
    """Merge two lists preserving order and removing duplicates."""
    return list(dict.fromkeys(base + extra))


def _vendored_native_roots(root: RootPackage) -> list[Path]:
    """Directories holding vendored Android .so files the Swift graph links.

    ``libNucleantMain.so`` needs ThorVG, wgpu, shaderc and spirv-cross at
    runtime, and none of them belong to the package the project names — they
    come from further down the Swift dependency tree. Every Nucleant package
    keeps its Android artifacts at ``Dependencies/android/<abi>/lib``, so the
    siblings of a path dependency of the project's Package.swift are the place
    to look. (Packages resolved from git are scanned by Gradle under the
    scratch checkouts.)
    """
    roots: list[Path] = []
    seen: set[Path] = set()
    for path in root.path_dependencies:
        if not path.is_dir():
            continue
        for candidate in [path, *sorted(path.parent.iterdir())]:
            if not candidate.is_dir():
                continue
            android = candidate / "Dependencies" / "android"
            if android.is_dir() and android not in seen:
                seen.add(android)
                roots.append(android)
    return roots
