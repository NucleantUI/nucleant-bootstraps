"""Writes Gradle project files (Kotlin DSL / .kts) for the Nucleant bootstrap.

Unlike the Kivy bootstrap this generates no SDL2, no CMake, and no p4a
compatibility layer.  A Nucleant app is a plain ``android.app.Activity`` hosting
a ``SurfaceView``, and everything below the Java line is Swift: Gradle
cross-compiles the SwiftPM package in ``app/swift/`` once per ABI (the pattern
from swiftlang/swift-android-examples), copies the products and the Swift
runtime into ``jniLibs/<abi>/``, and adds the Java that swift-java's jextract
generated to the app's source set.
"""

from __future__ import annotations

import shutil
import urllib.request
import zlib
from pathlib import Path
from enum import StrEnum

from ...config_models import AndroidServiceProtocol
from .swift_package_files import (
    JAVA_PACKAGE,
    SWIFT_PACKAGE_DIR,
    SWIFT_TARGET_NAME,
)

_GRADLE_VERSION = "9.5.0"
# Gradle commits the wrapper jar to their own repo; download it directly so
# nucleant never needs a system-installed `gradle`.
_GRADLE_WRAPPER_JAR_URL = (
    "https://raw.githubusercontent.com/gradle/gradle"
    f"/refs/tags/v{_GRADLE_VERSION}/gradle/wrapper/gradle-wrapper.jar"
)

# Android ABI -> (Swift target triple stem, Swift SDK resource dir, NDK triple).
# The Swift Android SDK lays its runtime out by its own arch names
# (swift-aarch64) and the NDK by triple (aarch64-linux-android), neither of
# which matches Gradle's ABI directory names — this table is the join.
# 64-bit only, matching the two Android platforms ksp_bootstraps defines
# (AndroidArm64Platform, AndroidX86_64Platform). There is no 32-bit entry
# because nothing can request one.
_SWIFT_ABIS: dict[str, tuple[str, str, str]] = {
    "arm64-v8a": ("aarch64-unknown-linux-android", "swift-aarch64", "aarch64-linux-android"),
    "x86_64": ("x86_64-unknown-linux-android", "swift-x86_64", "x86_64-linux-android"),
}

# Swift runtime shared libraries copied out of the SDK into jniLibs.  Android
# has no system Swift runtime, so anything the app touches has to ship with it.
_SWIFT_RUNTIME_LIBS = [
    "swiftCore",
    "swift_Concurrency",
    "swift_StringProcessing",
    "swift_RegexParser",
    "swift_Builtin_float",
    "swift_math",
    "swiftAndroid",
    "dispatch",
    "BlocksRuntime",
    "swiftSwiftOnoneSupport",
    "swiftDispatch",
    # @Observable — the whole Swift graph uses Observation, so every app links
    # it whether or not its own code names it.
    "swiftObservation",
    "Foundation",
    "FoundationEssentials",
    "FoundationInternationalization",
    "_FoundationICU",
    "swiftSynchronization",
]


class GradleBuildError(Exception):
    pass


# Templates a project can edit are written once and then read back, so a change
# to the defaults below does not reach a project that already has one. Each
# carries a version marker; when the default's version is newer, the project's
# copy is replaced and the old one kept beside it. Bump these whenever the
# corresponding default template changes in a way an app needs.
_TEMPLATE_VERSION_MARKER = "nucleant-template:"
_BUILD_GRADLE_TEMPLATE_VERSION = 1
_MANIFEST_TEMPLATE_VERSION = 1


def _template_version(text: str) -> int:
    """The version a template declares, or 0 if it predates the marker."""
    for line in text.splitlines()[:5]:
        if _TEMPLATE_VERSION_MARKER in line:
            digits = line.split(_TEMPLATE_VERSION_MARKER, 1)[1]
            digits = "".join(c for c in digits if c.isdigit())
            if digits:
                return int(digits)
    return 0


def _ensure_template(path: Path, default: str, version: int) -> str:
    """Return the template to use, refreshing the project's copy if it is stale.

    A stale copy is moved aside rather than deleted: it may carry hand edits, and
    silently discarding those would be worse than the staleness this fixes.
    """
    if not path.exists():
        print(f"{path.name} not found... Continuing with default template...")
        path.write_text(default, encoding="utf-8")
        return default

    existing = path.read_text(encoding="utf-8")
    found = _template_version(existing)
    if found >= version:
        return existing

    backup = path.with_suffix(path.suffix + f".v{found}.bak")
    backup.write_text(existing, encoding="utf-8")
    path.write_text(default, encoding="utf-8")
    print(
        f"[nucleant] {path.name} was version {found}, the generator needs "
        f"{version} — replaced it. Your copy is at {backup.name}; re-apply any "
        "edits from it."
    )
    return default


# The defaults written to <project>/build.tmpl.gradle.kts and
# <project>/AndroidManifest.tmpl.xml (`nucleant init`, or
# `nucleant android generate-templates`). A project edits its copy; bump the
# matching *_TEMPLATE_VERSION when the default changes in a way apps need.
DEFAULT_BUILD_GRADLE_TEMPLATE = """\
// nucleant-template: 1 — do not remove; the generator replaces this file when
// its own default is newer, keeping your copy as build.tmpl.gradle.kts.vN.bak.
plugins {
    id("{{ plugin_id }}")
}

{{ swift_config }}

android {
    namespace = "{{ package_name }}"
    compileSdk = {{ compile_sdk }}
{{ ndk_line }}    ndkPath = "{{ ndk_path }}"

    defaultConfig {
{{ app_id_lines }}        minSdk = {{ min_sdk }}
        targetSdk = {{ target_sdk }}

        ndk {
            abiFilters += setOf({{ abi_filters }})
        }
    }

    packaging {
        jniLibs {
            useLegacyPackaging = true
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    sourceSets {
        getByName("main") {
            jniLibs.srcDir(layout.buildDirectory.dir("generated/jniLibs").get().asFile)
            assets.srcDir(generatedAssetsDir)
            // jextract writes the Java bridge into the SwiftPM scratch tree;
            // compiling it from there avoids copying generated sources around.
            java.srcDir(swiftGeneratedJavaDir)
            java.srcDir(nucleantBridgeJavaDir)
            java.srcDir(swiftKitCoreJavaDir)
            // The Swift packages' own Java, from each one's Android/java:
            // NucleantApplication's NucleantActivity and NucleantSurfaceView,
            // and whatever Java any other package's Swift calls into. Staged
            // from the packages the Swift build resolved.
            java.srcDir(nucleantJavaDir){{ python_source_sets }}
        }
    }

    // CPython stdlib and packages contain underscore-prefixed directories
    // (e.g. zipfile/_path) that AGP's default aapt ignore pattern strips.
    // Override to keep them.
    androidResources {
        ignoreAssetsPatterns.clear()
        ignoreAssetsPatterns.addAll(listOf(
            "!.svn", "!.git", "!.ds_store", "!*.scc",
            "!CVS", "!thumbs.db", "!picasa.ini", "!*~",
            "python*", "lib-dynload", "site-packages"
        ))
    }
}

dependencies {
    // Drop extra .aar / .jar libraries into app/libs/.
    implementation(fileTree("libs") { include("*.aar", "*.jar") })
    // No swiftkit-core dependency: org.swift.swiftkit:swiftkit-core is not
    // published to any repository, so its sources are compiled out of the
    // swift-java checkout (swiftKitCoreJavaDir above).
{{ extra_deps }}
}

{{ build_tasks }}
"""

DEFAULT_ANDROID_MANIFEST_TEMPLATE = """\
<?xml version="1.0" encoding="utf-8"?>
<!-- nucleant-template: 1 — do not remove; the generator replaces this file when
     its own default is newer, keeping your copy as AndroidManifest.tmpl.xml.vN.bak. -->
<manifest xmlns:android="http://schemas.android.com/apk/res/android">

{{ permissions }}

    <!-- Vulkan 1.1 is the floor Nucleant renders against; below it the app has
         no rendering path at all, so keep it off those devices in the store. -->
    <uses-feature android:name="android.hardware.vulkan.version"
        android:version="0x401000"
        android:required="true" />

    <application
        android:label="{{ app_name }}"
        android:icon="@mipmap/ic_launcher"
        android:allowBackup="true"
        android:supportsRtl="true"
        android:hardwareAccelerated="true"
        android:theme="@android:style/Theme.DeviceDefault.NoActionBar">{{ meta_data }}
{{ services }}
        <activity
            android:name=".MainActivity"
            android:label="{{ app_name }}"
            android:launchMode="singleTask"
            android:configChanges="mcc|mnc|locale|touchscreen|keyboard|keyboardHidden|navigation|orientation|screenLayout|fontScale|uiMode|screenSize|smallestScreenSize|layoutDirection|density|colorMode|fontWeightAdjustment|grammaticalGender"
            android:theme="@android:style/Theme.DeviceDefault.NoActionBar"
            android:exported="true">{{ activity_meta_data }}
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
"""



# MainActivity of an app that bundles Python (nucleant.toml [python]). A plain
# string with __PACKAGE__ / __ABIS__ / __PYTHON__ filled in by
# write_main_activity, so the Java reads as Java.
#
# NucleantActivity knows nothing of Python — it is the building block under
# every Nucleant app — so the one Python step an Activity has to take is here,
# in the app's own subclass: make files of the zip, once per install, before
# the app's Swift starts. It needs nothing from NucleantActivity but
# startApp, the hook every app's MainActivity overrides anyway.
_PYTHON_MAIN_ACTIVITY = """\
package __PACKAGE__;

import android.content.pm.PackageInfo;
import android.os.Build;
import android.os.Bundle;
import android.util.Log;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.List;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;

import org.nucleantui.AppMain;
import org.nucleantui.NucleantActivity;

/**
 * This app's Activity.
 *
 * <p>Regenerating the project overwrites this file.
 *
 * <p>Everything an Android Nucleant app does at startup — unpacking the Swift
 * packages' resource bundles, creating the surface, the Choreographer loop,
 * the lifecycle forwarding — is {@link NucleantActivity}, which ships with
 * NucleantApplication. This subclass supplies what cannot live there: the
 * call into the app's own Swift, and the Python the app bundles
 * (nucleant.toml [python]).
 *
 * <p>libpython is one of the app's native libraries: libNucleantMain.so links
 * it, and it is loaded with it. The rest of Python — the standard library and
 * the project's packages — is one zip, res/raw/nucleant_python.zip. Python
 * reads files, so the zip is unpacked here, once per install, into the Python
 * home under the directory the app is started with:
 *
 * <pre>
 *   python/lib/__PYTHON__/              the standard library
 *   python/lib/__PYTHON__/lib-dynload/  its extension modules
 *   python/site_packages/              the project's packages
 * </pre>
 *
 * <p>Starting Python is the app's own Swift: this only puts the files there.
 */
public class MainActivity extends NucleantActivity {

    private static final String TAG = "nucleant";

    /** The ABIs the app was built for: the ones the zip has parts for. */
    private static final List<String> PYTHON_ABIS = Arrays.asList(__ABIS__);

    private Thread pythonUnpack;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        // On a thread of its own, started first: the launch after an install
        // writes thousands of files, and the surface is created meanwhile.
        // startApp waits for it.
        pythonUnpack = new Thread(this::unpackPython, "nucleant-python");
        pythonUnpack.start();
        super.onCreate(savedInstanceState);
    }

    /**
     * Start the app, once Python's files are there.
     *
     * <p>{@code AppMain} is jextract's class for this app's Swift target, so
     * naming it is only possible from here — NucleantActivity is compiled
     * without it.
     */
    @Override
    protected int startApp(String appPath) {
        try {
            pythonUnpack.join();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
        return AppMain.nucleantRunMain(appPath);
    }

    /**
     * Unpack the Python home, unless this install's is already there.
     *
     * <p>The stamp is the app's last update time, which every install and
     * update moves — a debug install over the last one included — and it is
     * written last, so a launch killed halfway unpacks again.
     */
    private void unpackPython() {
        File home = new File(getFilesDir(), "python");
        File stamp = new File(home, ".nucleant-unpacked");
        String install = installStamp();
        try {
            if (install != null && stamp.isFile() && install.equals(
                    new String(Files.readAllBytes(stamp.toPath()), StandardCharsets.UTF_8))) {
                return;
            }
            deleteTree(home);
            unpackZip(home, pythonAbi());
            if (install != null) {
                Files.write(stamp.toPath(), install.getBytes(StandardCharsets.UTF_8));
            }
        } catch (IOException e) {
            Log.e(TAG, "unpacking Python failed", e);
        }
    }

    private String installStamp() {
        try {
            PackageInfo info = getPackageManager().getPackageInfo(getPackageName(), 0);
            return Long.toString(info.lastUpdateTime);
        } catch (Exception e) {
            Log.e(TAG, "no package info; unpacking Python on every launch", e);
            return null;
        }
    }

    /** The ABI this device runs the app as: its first that the app was built for. */
    private static String pythonAbi() {
        for (String abi : Build.SUPPORTED_ABIS) {
            if (PYTHON_ABIS.contains(abi)) {
                return abi;
            }
        }
        return PYTHON_ABIS.get(0);
    }

    /**
     * The zip holds every ABI the app was built for; a device gets its own.
     * lib-dynload/&lt;abi&gt;/ goes beside the standard library it belongs to,
     * site_packages/&lt;abi&gt;/ becomes site_packages/, the rest is as it is.
     */
    private void unpackZip(File home, String abi) throws IOException {
        String dynload = "lib-dynload/" + abi + "/";
        String packages = "site_packages/" + abi + "/";
        byte[] buffer = new byte[1 << 16];
        try (ZipInputStream zip = new ZipInputStream(new BufferedInputStream(
                getResources().openRawResource(R.raw.nucleant_python), buffer.length))) {
            ZipEntry entry;
            while ((entry = zip.getNextEntry()) != null) {
                String name = entry.getName();
                if (name.startsWith("lib-dynload/")) {
                    if (!name.startsWith(dynload)) {
                        continue;
                    }
                    name = "lib/__PYTHON__/lib-dynload/" + name.substring(dynload.length());
                } else if (name.startsWith("site_packages/")) {
                    if (!name.startsWith(packages)) {
                        continue;
                    }
                    name = "site_packages/" + name.substring(packages.length());
                }
                if (("/" + name + "/").contains("/../")) {
                    throw new IOException("zip entry leaves the Python home: " + entry.getName());
                }
                File out = new File(home, name);
                if (entry.isDirectory()) {
                    out.mkdirs();
                    continue;
                }
                File parent = out.getParentFile();
                if (parent != null) {
                    parent.mkdirs();
                }
                try (OutputStream os = new BufferedOutputStream(
                        new FileOutputStream(out), buffer.length)) {
                    int n;
                    while ((n = zip.read(buffer)) > 0) {
                        os.write(buffer, 0, n);
                    }
                }
            }
        }
    }

    private static void deleteTree(File file) {
        File[] children = file.listFiles();
        if (children != null) {
            for (File child : children) {
                deleteTree(child);
            }
        }
        file.delete();
    }
}
"""


class GradleBuildFiles:

    # -------------------------------------------------------------------------
    # Root project files
    # -------------------------------------------------------------------------

    @staticmethod
    def write_root_build_gradle(dir: Path, plugins_list: list[str]) -> None:
        plugins = f"\n    ".join(plugins_list)
        content = f"""\
// Top-level build file - generated by nucleant
plugins {{
    id("com.android.application") version "8.9.1" apply false
    id("com.android.library") version "8.9.1" apply false
    {plugins}
}}
"""
        (dir / "build.gradle.kts").write_text(content, encoding="utf-8")

    @staticmethod
    def write_settings_gradle(dir: Path, app_name: str) -> None:
        content = f"""\
pluginManagement {{
    repositories {{
        google()
        mavenCentral()
        gradlePluginPortal()
    }}
}}

dependencyResolutionManagement {{
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories {{
        google()
        mavenCentral()
    }}
}}

rootProject.name = "{app_name}"
include(":app")
"""
        (dir / "settings.gradle.kts").write_text(content, encoding="utf-8")

    @staticmethod
    def write_gradle_properties(
        dir: Path,
        swift_path: str | None = None,
        swift_sdk: str | None = None,
    ) -> None:
        # The toolchain and the Swift SDK have to be the same release, or the
        # cross-compile fails. nucleant resolves both (swiftly + `swift sdk`)
        # and pins them here, so running ./gradlew by hand builds with the
        # same pair the CLI does.
        pins = ""
        if swift_path:
            pins += f"swift.path={str(swift_path).replace(chr(92), '/')}\n"
        if swift_sdk:
            pins += f"swift.sdk={swift_sdk}\n"
        content = (
            "# Project-wide Gradle settings - generated by nucleant\n"
            # -Xmx2g: 1g is not enough for AGP's resource merge on a project
            # this size. ReservedCodeCacheSize because the default 240m fills
            # up during the same task — "Out of space in CodeCache for adapters"
            # — once the Swift tasks have also run in this daemon.
            "org.gradle.jvmargs=-Xmx2g -XX:ReservedCodeCacheSize=512m "
            "-XX:MaxMetaspaceSize=1g -Dfile.encoding=UTF-8\n"
            # The Swift build tasks shell out and read the environment at
            # execution time, which the configuration cache rejects.
            "org.gradle.configuration-cache=false\n"
            "android.useAndroidX=true\n"
            "android.nonTransitiveRClass=true\n"
            "\n"
            "# Swift toolchain used to cross-compile the Main Swift Package.\n"
            "# Written by nucleant; the environment variable is used when unset.\n"
            "#   swift.path   (env: SWIFT_PATH)\n"
            "#   swift.sdk    (env: SWIFT_ANDROID_SDK)\n"
            "#   swift.config (env: SWIFT_BUILD_CONFIG), debug by default\n"
            + pins
        )
        (dir / "gradle.properties").write_text(content, encoding="utf-8")

    @staticmethod
    def write_local_properties(dir: Path, sdk_path: str) -> None:
        sdk_path = str(sdk_path).replace("\\", "/")
        (dir / "local.properties").write_text(f"sdk.dir={sdk_path}\n", encoding="utf-8")

    # -------------------------------------------------------------------------
    # Gradle wrapper
    # -------------------------------------------------------------------------

    @staticmethod
    def write_gradle_wrapper(dir: Path, java_path: str) -> None:
        wrapper_dir = dir / "gradle" / "wrapper"
        wrapper_dir.mkdir(parents=True, exist_ok=True)

        properties = (
            "distributionBase=GRADLE_USER_HOME\n"
            "distributionPath=wrapper/dists\n"
            f"distributionUrl=https\\://services.gradle.org/distributions/gradle-{_GRADLE_VERSION}-bin.zip\n"
            "networkTimeout=10000\n"
            "validateDistributionUrl=true\n"
            "zipStoreBase=GRADLE_USER_HOME\n"
            "zipStorePath=wrapper/dists\n"
        )
        (wrapper_dir / "gradle-wrapper.properties").write_text(
            properties, encoding="utf-8"
        )

        jar_path = wrapper_dir / "gradle-wrapper.jar"
        gradlew_path = dir / "gradlew"
        if jar_path.exists() and gradlew_path.exists():
            return

        _gh = f"https://raw.githubusercontent.com/gradle/gradle/refs/tags/v{_GRADLE_VERSION}"
        print(f"[nucleant] Downloading Gradle {_GRADLE_VERSION} wrapper files...")
        urllib.request.urlretrieve(_GRADLE_WRAPPER_JAR_URL, jar_path)
        urllib.request.urlretrieve(f"{_gh}/gradlew", gradlew_path)
        gradlew_path.chmod(0o755)
        urllib.request.urlretrieve(f"{_gh}/gradlew.bat", dir / "gradlew.bat")

    # -------------------------------------------------------------------------
    # App module
    # -------------------------------------------------------------------------

    @staticmethod
    def write_app_build_gradle(
        project_dir: Path,
        app_dir: Path,
        package_name: str,
        archs: list[StrEnum],
        compile_sdk: int,
        min_sdk: int,
        target_sdk: int,
        ndk_version: str | None = None,
        ndk_path: str | None | Path = None,
        aar: bool = False,
        gradle_dependencies: list[str] | None = None,
        version_name: str = "1.0",
        version_code: int = 1,
        post_build: Path | None = None,
        swift_main: Path | None = None,
        native_lib_dirs: list[Path] | None = None,
        swift_env: tuple[tuple[str, str], ...] = (),
        python_enabled: bool = False,
        python_version: str = "3.13",
        byte_compile_python: bool = True,
        uv_python: str | None = None,
        app_module: str = "",
    ) -> None:

        arch_values = [a.value for a in archs]
        abi_filters = ", ".join(f'"{a}"' for a in arch_values)
        arch_list_kts = abi_filters
        ndk_line = f'    ndkVersion = "{ndk_version}"\n' if ndk_version else ""
        plugin_id = "com.android.library" if aar else "com.android.application"

        app_id_lines = (
            ""
            if aar
            else f'        applicationId = "{package_name}"\n'
            f"        versionCode = {version_code}\n"
            f'        versionName = "{version_name}"\n'
        )

        extra_deps = "".join(
            f'    implementation("{dep}")\n' for dep in (gradle_dependencies or [])
        )

        ndk_path_str = str(ndk_path).replace("\\", "/") if ndk_path else ""
        # The Swift Android SDK's artifact bundles only carry triples from API
        # 28 up. The Swift side is built for max(min_sdk, 28), so a lower
        # min_api would let devices install an app whose libraries they cannot
        # load.
        if min_sdk < 28:
            print(
                f"[nucleant] min_api {min_sdk} is below 28, the Swift Android "
                "SDK's floor; the Swift libraries are built for API 28 and will "
                "not load on older devices. Set min_api = 28."
            )
        swift_config = GradleBuildFiles._swift_runtime_config(swift_main)
        if python_enabled:
            # Before the `android { }` block, which reads these while it
            # declares the source sets.
            swift_config += "\n" + GradleBuildFiles._python_config()
        build_tasks = GradleBuildFiles._swift_runtime_tasks(arch_values)
        build_tasks += GradleBuildFiles._swift_build_tasks(
            arch_values,
            swift_main,
            min_sdk,
            native_lib_dirs,
            swift_env,
            python_enabled=python_enabled,
        )
        python_source_sets = ""
        if python_enabled:
            # nucleant.toml [python] enabled = true: libpython with the app's
            # native libraries, the standard library and the project's packages
            # as one zip the Activity unpacks (see write_main_activity).
            build_tasks += "\n" + GradleBuildFiles._python_tasks(
                arch_list_kts,
                python_version,
                byte_compile_python,
                uv_python,
                app_module,
            )
            python_source_sets = (
                "\n            // Python (nucleant.toml [python]): libpython per ABI, and"
                "\n            // res/raw/nucleant_python.zip, the Python home."
                "\n            jniLibs.srcDir(pythonLibsDir)"
                "\n            res.srcDir(generatedPythonResDir)"
            )
        build_tasks += GradleBuildFiles._post_build_task(post_build, python_enabled)

        template_path = project_dir / "build.tmpl.gradle.kts"

        default_template = DEFAULT_BUILD_GRADLE_TEMPLATE
        template_content = _ensure_template(
            template_path, default_template, _BUILD_GRADLE_TEMPLATE_VERSION
        )

        build_content = template_content.replace("{{ plugin_id }}", plugin_id)
        build_content = build_content.replace("{{ package_name }}", package_name)
        build_content = build_content.replace("{{ compile_sdk }}", str(compile_sdk))
        build_content = build_content.replace("{{ ndk_line }}", ndk_line)
        build_content = build_content.replace("{{ ndk_path }}", ndk_path_str)
        build_content = build_content.replace("{{ app_id_lines }}", app_id_lines)
        build_content = build_content.replace("{{ min_sdk }}", str(min_sdk))
        build_content = build_content.replace("{{ target_sdk }}", str(target_sdk))
        build_content = build_content.replace("{{ abi_filters }}", abi_filters)
        build_content = build_content.replace("{{ extra_deps }}", extra_deps)
        build_content = build_content.replace(
            "{{ python_source_sets }}", python_source_sets
        )
        build_content = build_content.replace("{{ swift_config }}", swift_config)
        build_content = build_content.replace("{{ build_tasks }}", build_tasks)

        (app_dir / "build.gradle.kts").write_text(build_content, encoding="utf-8")
        (app_dir / "libs").mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------------------
    # Swift build tasks
    # -------------------------------------------------------------------------

    @staticmethod
    def _swift_build_tasks(
        arch_values: list[str],
        swift_main: Path | None,
        min_sdk: int,
        native_lib_dirs: list[Path] | None,
        swift_env: tuple[tuple[str, str], ...] = (),
        python_enabled: bool = False,
    ) -> str:
        """Cross-compile the Main Swift Package once per ABI and stage the result.

        With Python enabled, each ABI's ``swift build`` is also handed that
        ABI's Python library (``pythonSwiftArguments``, from
        ``_python_config``): the packages that link Python name the library,
        and only the build knows where this app's copy of it is.

        Three things end up in the build:

        * ``libNucleantMain.so`` — the app, its framework and the JNI bridge, all
          in one library (see swift_package_files).
        * the vendored native libraries the Swift graph links — ThorVG, wgpu,
          shaderc, spirv-cross. They come from packages further down the
          dependency tree, not from anything the project names directly, so they
          are collected by directory rather than by name.
        * jextract's generated Java, compiled straight out of the SwiftPM
          scratch tree by the source set above.

        The Swift SDK triple carries the API level, and it must be the app's own
        ``minSdk``: the artifact bundles have no triples below android28, and a
        library built for a higher level than the app declares will fail to load
        on a device that is allowed to install it.
        """
        if swift_main is None:
            return ""

        api = max(min_sdk, 28)
        entries = "\n".join(
            f'    "{abi}" to "{_SWIFT_ABIS[abi][0]}{api}",'
            for abi in arch_values
            if abi in _SWIFT_ABIS
        )
        vendored = "\n".join(
            f'    "{d.as_posix()}",' for d in (native_lib_dirs or [])
        )
        extra_env = "\n".join(
            f'        environment("{k}", "{v}")' for k, v in swift_env
        )
        python_args = (
            "\n        // The Python library of this ABI, for the packages that link it."
            "\n        args(pythonSwiftArguments(abi))"
            if python_enabled
            else ""
        )

        return """
// ── Swift ────────────────────────────────────────────────────────────────────
// The Main Swift Package, cross-compiled per ABI. One `swift build` produces
// the whole native side of the app.

/** ABI -> the Swift SDK triple to build it with. */
/**
 * Build configuration for the Swift package.
 *
 * Debug by default: a release build optimises the whole dependency graph —
 * NucleantSwiftUI, NucleantVulkan, NucleantThorVG and swift-syntax — which is
 * minutes per change while iterating, and the APK being assembled here is
 * itself debug. Set `swift.config=release` (or SWIFT_BUILD_CONFIG) for a
 * shipping build.
 */
val swiftBuildConfig: String =
    (project.findProperty("swift.config") as String?)
        ?: System.getenv("SWIFT_BUILD_CONFIG")
        ?: "debug"

val swiftTargets = mapOf(
{entries}
)

/**
 * Directories holding vendored Android .so files the Swift graph links — one
 * per dependency that ships them, already narrowed to the right ABI by the
 * `<dir>/<abi>/lib` layout every Nucleant package uses.
 */
val vendoredNativeRoots = listOf<String>(
{vendored}
)

val buildSwiftAll = tasks.register("buildSwiftAll") {
    group = "swift"
    description = "Cross-compile the Main Swift Package for every ABI"
}

swiftTargets.forEach { (abi, triple) ->
    val build = tasks.register<Exec>("buildSwift_$abi") {
        group = "swift"
        description = "swift build -c $swiftBuildConfig --swift-sdk $triple"
        workingDir = swiftMainDir
        // One scratch path for all ABIs: SwiftPM keys its own subdirectories by
        // triple, and sharing the root lets the host-side jextract tool be built
        // once rather than per ABI — which is most of the build time.
        commandLine(
            swiftExecutable, "build",
            "-c", swiftBuildConfig,
            "--swift-sdk", triple,
            "--scratch-path", swiftScratch.absolutePath,
            "--disable-sandbox",
            // Nothing downstream reads the index store; only an editor would.
            "--disable-index-store"
        ){python_args}
        environment("SWIFT_ANDROID_ABI", abi)
        // The Nucleant packages decide their platform from this rather than
        // from the triple: Package.swift is evaluated by the *host* toolchain,
        // so `#if os(Android)` there would describe the build machine.
        environment("SWIFT_ANDROID_HOME", swiftSdkBundleProvider.get().absolutePath)
        environment("ANDROID_BUILD", "1")
        // The toolchain's own bin first, so anything SwiftPM spawns (plugins,
        // `swift-frontend`) comes from the same release as the SDK.
        environment("PATH", File(swiftExecutable).parentFile?.let {
            it.absolutePath + File.pathSeparator + System.getenv("PATH")
        } ?: System.getenv("PATH"))
        // nucleant.toml [swift.env]
{extra_env}
    }

    // SwiftPM emits one `<Package>_<Target>.resources` directory per target
    // that declares resources. `Bundle.module` cannot find them on Android —
    // it resolves against the executable's directory — so they are shipped as
    // assets and unpacked beside the app's files, where the code looks for
    // them by path instead.
    val stageResources = tasks.register<Copy>("stageSwiftResources_$abi") {
        group = "swift"
        description = "Stage $abi SwiftPM resource bundles into assets"
        dependsOn(build)
        from(File(swiftScratch, "$triple/$swiftBuildConfig")) {
            include("**/*.resources/**")
        }
        into(generatedAssetsDir)
        // SwiftPM copies resources out of the read-only git checkouts as they
        // are, and Copy keeps that: the next copy over them fails with
        // "Permission denied" once a resource changes. So the staged copies
        // are made writable, and read-only ones an earlier build left are
        // removed first.
        filePermissions { user { read = true; write = true } }
        doFirst {
            generatedAssetsDir.listFiles { file -> file.name.endsWith(".resources") }
                ?.forEach { it.deleteRecursively() }
        }
    }

    val stage = tasks.register<Copy>("stageSwift_$abi") {
        group = "swift"
        description = "Stage $abi Swift products into jniLibs"
        dependsOn(build)
        duplicatesStrategy = DuplicatesStrategy.INCLUDE

        from(File(swiftScratch, "$triple/$swiftBuildConfig")) {
            include("*.so")
        }
        vendoredNativeRoots.forEach { root ->
            from(File(root, "$abi/lib")) { include("*.so") }
        }
        // Packages resolved from git sit under the scratch path's checkouts,
        // which only exist once SwiftPM has resolved — hence a provider,
        // evaluated when the copy runs rather than when it is configured.
        from(provider {
            (File(swiftScratch, "checkouts").listFiles() ?: emptyArray())
                .map { File(it, "Dependencies/android/$abi/lib") }
                .filter { it.isDirectory }
        }) { include("*.so") }
        into(File(generatedJniLibsDir.get().asFile, abi))
    }

    buildSwiftAll.configure { dependsOn(stage, stageResources) }
}

tasks.named("preBuild") {
    dependsOn(buildSwiftAll)
}

/**
 * The Swift packages' Android/java, into nucleantJavaDir (see there). After the
 * Swift build, which has resolved the packages by then. A Sync, so Java from a
 * package that left the graph goes with it.
 */
val stagePackageJava = tasks.register<Sync>("stagePackageJava") {
    group = "swift"
    description = "Stage the Swift packages' Android/java for javac"
    dependsOn(buildSwiftAll)
    from(provider {
        swiftPackageDirs().map { File(it, "Android/java") }.filter { it.isDirectory }
    })
    into(nucleantJavaDir)
    // Git checkouts are read-only and a copy keeps that, so the next sync could
    // not replace what it staged.
    filePermissions { user { read = true; write = true } }
    dirPermissions { user { read = true; write = true; execute = true } }
    // The same class from two packages is a mistake to stop at, not to pick from.
    duplicatesStrategy = DuplicatesStrategy.FAIL
}

// The Java bridge does not exist until jextract has run, so compiling it has to
// wait for the Swift build rather than merely for the source set to be declared.
tasks.withType<JavaCompile>().configureEach {
    dependsOn(buildSwiftAll, stagePackageJava)
    // Two of swiftkit-core's annotations are documented with JDK Flight
    // Recorder metadata (jdk.jfr), which Android's class library does not have.
    // They carry no behaviour, and the generated code imports the package by
    // wildcard — NonNull and Nullable keep it non-empty — so dropping them
    // costs nothing. Excluded on the task because AGP's source set has no
    // filter to configure.
    exclude("**/org/swift/swiftkit/core/annotations/ThreadSafe.java")
    exclude("**/org/swift/swiftkit/core/annotations/Unsigned.java")
}

tasks.configureEach {
    if (name.startsWith("merge") && name.endsWith("JniLibFolders")) {
        dependsOn(buildSwiftAll)
    }
}
// ─────────────────────────────────────────────────────────────────────────────
""".replace("{swift_main}", swift_main.as_posix()).replace(
            "{entries}", entries
        ).replace("{vendored}", vendored).replace("{extra_env}", extra_env).replace(
            "{python_args}", python_args
        )

    @staticmethod
    def _python_config() -> str:
        """Where the Python the app bundles is, and how ``swift build`` gets it.

        nucleant stages CPython for Android beside the app module when it
        generates the project (``NucleantUIGradleBuilder._stage_python``):
        ``python/lib/<abi>`` holds libpython and the libraries it loads. That
        one directory is both a jniLibs source — its layout is jniLibs' own —
        and the library search path each ABI's ``swift build`` is given.
        """
        return """\
// ── Python ───────────────────────────────────────────────────────────────────
// nucleant.toml [python] enabled = true. nucleant stages CPython for Android
// (../python) and the project's packages (../site_packages) when it generates
// this project; the tasks at the bottom of this file pack them into the app.

/**
 * libpython and the libraries it loads, one directory per ABI. Packaged with
 * the app's native libraries, and where `swift build` finds the Python library.
 */
val pythonLibsDir = rootProject.file("python/lib")

/** The Python home as one zip, a raw resource: res/raw/nucleant_python.zip. */
val generatedPythonResDir = layout.buildDirectory.dir("generated/pythonRes").get().asFile

/**
 * What hands `swift build` the Python library of an ABI. On the command line
 * because a package that links Python only names the library ("python3.13"):
 * where this app's copy is, only this build knows, and a package resolved from
 * a release may not carry a search path of its own.
 */
fun pythonSwiftArguments(abi: String): List<String> =
    listOf("-Xlinker", "-L" + File(pythonLibsDir, abi).absolutePath)
// ─────────────────────────────────────────────────────────────────────────────"""

    @staticmethod
    def _swift_runtime_config(swift_main: Path | None = None) -> str:
        """Locates the installed Swift Android SDK.

        The app compiles no Swift, but it packages Swift libraries — the
        nucleant wheel's — and Android has no system Swift runtime, so the
        runtime has to come from somewhere. It comes from here, the same place it
        always did. The bootstrap AAR deliberately does not carry a second copy:
        with one toolchain installed, two copies is just two copies.

        Kotlin script top-level vals initialize in source order, so this has to
        precede the tasks that use it.
        """
        main_dir = swift_main.as_posix() if swift_main else ""
        return """\
// ── Swift runtime ────────────────────────────────────────────────────────────
// Where the toolchain, the Swift SDK and the generated sources are. The Main
// Swift Package itself is built by the tasks at the bottom of this file.

/**
 * The `swift` to build with. nucleant pins it in gradle.properties to the
 * toolchain it installed (swiftly), because it has to be the same release as
 * the Swift Android SDK.
 */
val swiftExecutable: String =
    (project.findProperty("swift.path") as String?)
        ?: System.getenv("SWIFT_PATH")
        ?: "swift"

data class SwiftAbi(val runtimeDir: String, val ndkTriple: String)

val generatedJniLibsDir = layout.buildDirectory.dir("generated/jniLibs")

// Declared here, not beside the tasks that use them: a .kts script initializes
// its top-level vals in source order, and the `android { }` block below reads
// swiftGeneratedJavaDir while declaring its source sets — so anything defined
// after that block is still null when AGP asks for it.
val swiftMainDir = file("{swift_main}")
val swiftScratch = layout.buildDirectory.dir("swift").get().asFile

/**
 * jextract's output. The plugin writes it under a path keyed by the package
 * directory name; `index-build` copies are an editor artifact and must be
 * skipped, or the same classes get compiled twice.
 *
 * The directory does not exist until the Swift build has run, which is later
 * than this is read — hence the fallback, so the source set has a path to name
 * either way.
 */
/**
 * swiftkit-core's Java, compiled from the checkout SwiftPM already made.
 *
 * jextract's output calls into it (`SwiftLibraries.loadLibraryWithFallbacks`),
 * so it has to be on the compile path. Taking the sources from the checkout
 * rather than resolving a jar from Maven guarantees it is the exact revision
 * whose jextract generated the code being compiled against it.
 */
val swiftKitCoreJavaDir = provider {
    File(swiftScratch, "checkouts/swift-java/SwiftKitCore/src/main/java")
}

val generatedAssetsDir = layout.buildDirectory.dir("generated/swiftAssets").get().asFile

/**
 * jextract's output for one target, wherever SwiftPM put it.
 *
 * The plugin keys its output on the *package* directory name (lowercased) and
 * the target name. There are two: the app's own target, holding the entry point,
 * and NucleantApplication's, holding the surface/input/lifecycle edge — one
 * generated Java class each, both in org.nucleantui.
 */
fun jextractJavaDir(packageDir: String, target: String): File {
    val pattern = "plugins/outputs/$packageDir/$target" +
        "/destination/JExtractSwiftPlugin/src/generated/java"
    return swiftScratch.walkTopDown()
        .filter { it.isDirectory && it.path.endsWith(pattern) && !it.path.contains("index-build") }
        .maxByOrNull { it.lastModified() }
        ?: File(swiftScratch, pattern)
}

val swiftGeneratedJavaDir = provider {
    jextractJavaDir(swiftMainDir.name.lowercase(), "{swift_target}")
}

/** org.nucleantui.NucleantBridge — ships with NucleantApplication. */
val nucleantBridgeJavaDir = provider {
    jextractJavaDir("nucleantapplication", "NucleantBridge")
}

/**
 * The Java half of the Swift packages, compiled with the app: the `Android/java`
 * of every package in the Swift graph that has one. NucleantApplication's is
 * org.nucleantui.NucleantActivity and NucleantSurfaceView; others carry the
 * Java their Swift calls into (Android callback classes Swift cannot subclass).
 *
 * `stagePackageJava` fills it after the Swift build, from the packages SwiftPM
 * resolved for it, so the Java is always the same checkout as the Swift built
 * next to it. A fixed directory, because AGP reads the source sets before any
 * task has run.
 */
val nucleantJavaDir = layout.buildDirectory.dir("generated/packageJava").get().asFile

/**
 * Every package SwiftPM resolved for the Main Swift Package, as a directory: a
 * git checkout under the scratch path, or a local path package where it is.
 * Read from SwiftPM's own record of the graph (workspace-state.json), so it is
 * exactly what the Swift build used. Empty before the first resolve.
 */
@Suppress("UNCHECKED_CAST")
fun swiftPackageDirs(): List<File> {
    val state = File(swiftScratch, "workspace-state.json")
    if (!state.isFile) return emptyList()
    val workspace = groovy.json.JsonSlurper().parse(state) as Map<String, Any?>
    val dependencies = (workspace["object"] as? Map<String, Any?>)
        ?.get("dependencies") as? List<Map<String, Any?>>
        ?: return emptyList()
    return dependencies.mapNotNull { dependency ->
        val packageState = dependency["state"] as? Map<String, Any?> ?: return@mapNotNull null
        val subpath = dependency["subpath"] as? String ?: return@mapNotNull null
        val path = packageState["path"] as? String
        when (packageState["name"]) {
            "fileSystem" -> path?.let(::File)
            "edited" -> path?.let(::File) ?: File(swiftMainDir, "Packages/$subpath")
            else -> File(swiftScratch, "checkouts/$subpath")
        }
    }
}

/**
 * Root holding the installed Android Swift SDK artifact bundles. Checked in the
 * order SwiftPM itself checks, so an SDK installed with `swift sdk install` is
 * found without configuration.
 */
fun swiftSdkRoot(): File {
    val configured =
        (project.findProperty("swift.sdk.path") as String?) ?: System.getenv("SWIFT_SDK_PATH")
    if (configured != null) return File(configured)

    val home = System.getProperty("user.home")
    val candidates = listOf(
        File(home, "Library/org.swift.swiftpm/swift-sdks"),
        File(home, ".config/swiftpm/swift-sdks"),
        File(home, ".swiftpm/swift-sdks")
    )
    return candidates.firstOrNull { it.isDirectory }
        ?: throw GradleException(
            "No Swift SDK directory found. Install the Android Swift SDK with " +
                "`swift sdk install <url>`, or set swift.sdk.path / SWIFT_SDK_PATH."
        )
}

/**
 * The SDK bundle to take the runtime from. Bundle names are date-stamped, so
 * lexicographic sort puts the newest last — the rule pyswiftkit-builder applies.
 *
 * It must be the toolchain that built the Swift libraries in the wheels and in
 * the bootstrap AAR: Swift's ABI is stable on Darwin only.
 */
fun swiftSdkBundle(): File {
    val root = swiftSdkRoot()
    val configured =
        (project.findProperty("swift.sdk") as String?) ?: System.getenv("SWIFT_ANDROID_SDK")
    if (configured != null) {
        val named = File(root, "$configured.artifactbundle")
        if (!named.isDirectory) {
            throw GradleException("Swift Android SDK not found: $named")
        }
        return named
    }
    val bundles = (root.listFiles() ?: emptyArray())
        .filter { it.isDirectory && it.name.endsWith("_android.artifactbundle") }
        .sortedBy { it.name }
    return bundles.lastOrNull()
        ?: throw GradleException(
            "No *_android.artifactbundle in $root. Install one with " +
                "`swift sdk install <url>`, or set swift.sdk / SWIFT_ANDROID_SDK."
        )
}

// Resolved lazily: without this a missing Swift SDK would fail *configuration*,
// so even `./gradlew tasks` would break on a machine that only wants to look.
val swiftSdkBundleProvider = providers.provider { swiftSdkBundle() }
// ─────────────────────────────────────────────────────────────────────────────""".replace("{swift_main}", main_dir).replace(
            "{swift_target}", SWIFT_TARGET_NAME
        )

    @staticmethod
    def _swift_runtime_tasks(arch_values: list[str]) -> str:
        """Copy the Swift runtime into jniLibs/<abi>, once per ABI."""
        unsupported = [a for a in arch_values if a not in _SWIFT_ABIS]
        if unsupported:
            raise GradleBuildError(
                f"No Swift Android SDK runtime for arch(es) {unsupported}. "
                f"Supported: {sorted(_SWIFT_ABIS)}"
            )

        abi_entries = "\n".join(
            f'    "{abi}" to SwiftAbi("{_SWIFT_ABIS[abi][1]}", "{_SWIFT_ABIS[abi][2]}"),'
            for abi in arch_values
        )
        runtime_libs = ", ".join(f'"{lib}"' for lib in _SWIFT_RUNTIME_LIBS)

        return """
// ── Swift runtime staging ────────────────────────────────────────────────────

val swiftRuntimeAbis = mapOf(
{abi_entries}
)

val swiftRuntimeLibs = listOf<String>({runtime_libs})

val copySwiftRuntime = tasks.register<Copy>("copySwiftRuntime") {
    group = "swift"
    description = "Stage the Swift runtime from the installed SDK into jniLibs/<abi>"

    duplicatesStrategy = DuplicatesStrategy.INCLUDE

    swiftRuntimeAbis.forEach { (abi, info) ->
        // filter{exists}: which runtime libs a bundle ships moves between
        // snapshots, and a missing one is not fatal here — it would have failed
        // at link time wherever it was actually needed.
        from(
            swiftSdkBundleProvider.map { bundle ->
                swiftRuntimeLibs.map { lib ->
                    File(
                        bundle,
                        "swift-android/swift-resources/usr/lib/${info.runtimeDir}/android/lib$lib.so"
                    )
                }.filter { it.exists() }
            }
        ) {
            into(abi)
        }

        // libc++_shared is an NDK library, not a Swift one, but the Swift
        // runtime links against it and Android ships no system copy.
        from(
            swiftSdkBundleProvider.map { bundle ->
                File(
                    bundle,
                    "swift-android/ndk-sysroot/usr/lib/${info.ndkTriple}/libc++_shared.so"
                )
            }
        ) {
            into(abi)
        }
    }

    into(generatedJniLibsDir)
}

tasks.named("preBuild") {
    dependsOn(copySwiftRuntime)
}

tasks.configureEach {
    if (name.startsWith("merge") && name.endsWith("JniLibFolders")) {
        dependsOn(copySwiftRuntime)
    }
}
// ─────────────────────────────────────────────────────────────────────────────
""".replace("{abi_entries}", abi_entries).replace("{runtime_libs}", runtime_libs)

    @staticmethod
    def _post_build_task(post_build: Path | None, python_enabled: bool = False) -> str:
        """Gradle Exec task that runs the user's post_build hook against the
        staged app tree, after the staging tasks have populated
        src/main/{assets,jniLibs} and build/generated, but before AGP
        merges/packages it.

        This is the Gradle-native equivalent of the xcode post-build run_script
        phase: it executes inside the build process, not in the Python CLI.
        """
        if post_build is None:
            return ""

        script = str(post_build).replace("\\", "/")
        python_deps = ""
        if python_enabled:
            python_deps = (
                "\n    dependsOn(zipPython)"
                "\n    copySitePackagesNativeLibsTasks.forEach {{ dependsOn(it) }}"
                '\n    dependsOn("copySitePackagesJava")'
                '\n    dependsOn("copySitePackagesKotlin")'
            ).replace("{{", "{").replace("}}", "}")
        if post_build.suffix == ".py":
            command_line = f'commandLine("uv", "run", postBuildScript.absolutePath)'
        else:
            command_line = f"commandLine(postBuildScript.absolutePath)"

        return f"""
// ── post_build hook ──────────────────────────────────────────────────────────
// Runs the user's android.post_build script on the staged app content before
// AGP merges/packages it — the last point at which app content can be modified.
val nucleantPostBuild = tasks.register<Exec>("nucleantPostBuild") {{
    group = "nucleant"
    description = "Run user post_build hook on staged app content before packaging"
    val appSrcRoot = rootProject.projectDir.parentFile.parentFile
    val postBuildScript = file("$appSrcRoot/{script}")
    workingDir = appSrcRoot
    environment("WHEELHOUSE", file("$appSrcRoot/wheelhouse").absolutePath)
    environment("APP_MAIN", file("src/main").absolutePath)
    {command_line}

    // Content must be fully staged before the hook runs.
    dependsOn(copySwiftRuntime)
    dependsOn(buildSwiftAll){python_deps}
}}

// Make the packaging-input merge tasks wait for the hook, so its edits land
// inside the APK/AAR.
tasks.configureEach {{
    if (name.startsWith("merge") &&
        (name.endsWith("Assets") || name.endsWith("JniLibFolders"))) {{
        dependsOn(nucleantPostBuild)
    }}
}}
// ─────────────────────────────────────────────────────────────────────────────"""

    @staticmethod
    def _python_tasks(
        arch_list_kts: str,
        python_version: str,
        byte_compile_default: bool,
        uv_python: str | None = None,
        app_module: str = "",
    ) -> str:
        """Pack the Python home — standard library, its extension modules and
        the project's packages — into the zip the Activity unpacks, and bring
        the Java, Kotlin and native libraries packages ship in their dot
        directories into the app."""
        kt_bool = str(byte_compile_default).lower()
        # Byte-compile with a uv-managed interpreter pinned to the bundled
        # runtime's version so .pyc magic numbers match; bare python3 would
        # use whatever the host happens to have.
        uv_py = uv_python or python_version
        return f"""\
abstract class OptimizePythonTask : DefaultTask() {{
    @get:Input
    abstract val shouldCompile: Property<Boolean>

    @get:Input
    abstract val targetPath: Property<String>

    @get:Input
    abstract val ndkDir: Property<String>

    // The app's own top-level package. junkDirs below is a size heuristic aimed
    // at dependencies, and it matches on bare directory name anywhere in the
    // tree — so an app package with an `examples/` (or `tests/`, `bin/`, ...)
    // subpackage would have its own source deleted and fail at import. Nothing
    // under this directory is ever "junk".
    @get:Input
    abstract val protectedPackage: Property<String>

    @TaskAction
    fun runOptimization() {{
        val path = targetPath.get()
        val dir = File(path)
        if (!dir.exists()) return

        val doCompile = shouldCompile.get()

        if (doCompile) {{
            ProcessBuilder("uv", "run", "--no-project", "--python", "{uv_py}", "python", "-m", "compileall", "-b", "-o", "2", "-j", "0", "-q", path)
                .redirectErrorStream(true)
                .start()
                .waitFor()
        }}

        val junkExts = mutableListOf(".pyi", ".c", ".cpp", ".h", ".pyx", ".pxd", ".md", ".rst")
        if (doCompile) {{
            junkExts.add(".py")
        }}

        val junkDirs = setOf("tests", "test", "docs", "doc", "examples", "example", "tutorials", "benchmarks", "perf", ".mypy_cache", ".pytest_cache", "__pycache__", "bin", "unittest")
        val allFiles = dir.walkBottomUp().toList()

        allFiles.parallelStream().forEach {{ f ->
            if (f.isFile && junkExts.any {{ ext -> f.name.endsWith(ext) }}) {{
                f.delete()
            }}
        }}

        // Matched on ancestry rather than a fixed root: this task's directory is
        // the staging root, and the app package sits under
        // site-packages/<abi>/ inside it, not directly beneath.
        val protectedName = protectedPackage.get()

        allFiles.forEach {{ f ->
            if (f.isDirectory && junkDirs.contains(f.name) && f.exists()) {{
                val isAppOwn = protectedName.isNotEmpty() &&
                    generateSequence(f.parentFile) {{ it.parentFile }}
                        .any {{ it.name == protectedName }}
                if (!isAppOwn) {{
                    f.deleteRecursively()
                }}
            }}
        }}

        val os = org.gradle.internal.os.OperatingSystem.current()
        val hostTag = if (os.isWindows) "windows-x86_64" else if (os.isMacOsX) "darwin-x86_64" else "linux-x86_64"
        val stripExe = if (os.isWindows) "llvm-strip.exe" else "llvm-strip"
        val stripTool = File(ndkDir.get(), "toolchains/llvm/prebuilt/$hostTag/bin/$stripExe")

        if (stripTool.exists()) {{
            val soFiles = dir.walkTopDown().filter {{ it.isFile && it.name.endsWith(".so") }}.toList()
            soFiles.parallelStream().forEach {{ f ->
                ProcessBuilder(stripTool.absolutePath, "--strip-unneeded", f.absolutePath)
                    .start()
                    .waitFor()
            }}
        }}
    }}
}}

val pythonAbis = listOf({arch_list_kts})
// What nucleant staged for this project (see _python_config above).
val pythonSourceDir = rootProject.file("python")
val sitePackagesDir = rootProject.file("site_packages")
val pythonStagingDir = layout.buildDirectory.dir("python_staging").get().asFile

// The Python home, laid out as the Activity unpacks it, with the parts that
// differ per ABI still under their ABI:
//   lib/python{python_version}/      the standard library
//   lib-dynload/<abi>/     its extension modules
//   site_packages/<abi>/   the project's packages
// A Sync, so a module that left the project leaves the app too.
val stagePython = tasks.register<Sync>("stagePython") {{
    group = "python"
    description = "Stage the standard library and the project's packages"

    from(File(pythonSourceDir, "stdlib")) {{
        into("lib/python{python_version}")
    }}
    pythonAbis.forEach {{ abi ->
        from(File(pythonSourceDir, "lib-dynload/$abi")) {{
            into("lib-dynload/$abi")
        }}
        from(File(sitePackagesDir, abi)) {{
            exclude(".libs/**", ".java/**", ".kotlin/**", ".gradle/**")
            into("site_packages/$abi")
        }}
    }}
    into(pythonStagingDir)
}}

val optimizePython = tasks.register<OptimizePythonTask>("optimizePython") {{
    group = "python"
    description = "Byte-compile and strip the staged Python"
    dependsOn(stagePython)

    val isCmdLineForced = project.hasProperty("forceCompile")
    val isReleaseBuild = gradle.startParameter.taskNames.any {{
        it.contains("Release", ignoreCase = true)
    }}
    val androidExt = project.extensions.getByType(com.android.build.gradle.BaseExtension::class.java)

    shouldCompile.set(isReleaseBuild || isCmdLineForced || {kt_bool})
    targetPath.set(pythonStagingDir.absolutePath)
    ndkDir.set(androidExt.ndkDirectory.absolutePath)
    protectedPackage.set("{app_module}")
}}

// One zip rather than thousands of small files: it is unpacked once per
// install, not copied out of the APK on every launch. A raw resource and not
// an asset, because NucleantActivity copies every asset beside the app's files
// at each start, and this one is for the generated MainActivity alone.
val zipPython = tasks.register<Zip>("zipPython") {{
    group = "python"
    description = "Pack the Python home into res/raw/nucleant_python.zip"
    dependsOn(optimizePython)

    archiveFileName.set("nucleant_python.zip")
    destinationDirectory.set(File(generatedPythonResDir, "raw"))

    from(pythonStagingDir)

    entryCompression = ZipEntryCompression.DEFLATED
    // The same content gives the same zip, so an unchanged Python does not
    // make every build repackage the resources.
    isPreserveFileTimestamps = false
    isReproducibleFileOrder = true
}}

tasks.register<Copy>("copySitePackagesJava") {{
    group = "python"
    description = "Copy .java sources from site-packages into the app java source set"
    val srcDir = pythonAbis.map {{ File(sitePackagesDir, "$it/.java") }}.firstOrNull {{ it.exists() }}
    if (srcDir != null) {{
        from(srcDir)
        into("src/main/java")
    }}
}}

tasks.register<Copy>("copySitePackagesKotlin") {{
    group = "python"
    description = "Copy .kotlin sources from site-packages into the app kotlin source set"
    val srcDir = pythonAbis.map {{ File(sitePackagesDir, "$it/.kotlin") }}.firstOrNull {{ it.exists() }}
    if (srcDir != null) {{
        from(srcDir)
        into("src/main/kotlin")
    }}
}}

val copySitePackagesNativeLibsTasks = pythonAbis.map {{ abi ->
    tasks.register<Copy>("copySitePackagesNativeLibs_${{abi}}") {{
        group = "python"
        description = "Copy .libs/$abi native libraries into jniLibs/$abi"
        val srcPath = File(sitePackagesDir, "$abi/.libs/$abi").absolutePath
        onlyIf {{ File(srcPath).exists() }}
        from(srcPath) {{
            include("*.so")
        }}
        into("src/main/jniLibs/$abi")
    }}
}}

tasks.named("preBuild") {{
    dependsOn(zipPython)
    copySitePackagesNativeLibsTasks.forEach {{ dependsOn(it) }}
    dependsOn("copySitePackagesJava")
    dependsOn("copySitePackagesKotlin")
}}

// What reads the app's resources reads the zip: AGP's merge/package/process
// tasks of every variant.
tasks.configureEach {{
    if (name.endsWith("Resources") || name.endsWith("SourceSetPaths")) {{
        dependsOn(zipPython)
    }}
}}
"""

    # -------------------------------------------------------------------------
    # AndroidManifest
    # -------------------------------------------------------------------------

    @staticmethod
    def write_android_manifest(
        main_dir: Path,
        package_name: str,
        project_dir: Path,
        app_name: str,
        permissions: list[str] | None = None,
        meta_data: dict[str, str] | None = None,
        services: list[AndroidServiceProtocol] | None = None,
        entrypoint: str | None = None,
        presplash_name: str | None = None,
        presplash_type: str | None = None,
        presplash_color: str | None = None,
    ) -> None:
        """The manifest, including the meta-data the bootstrap AAR reads.

        ``org.nucleantui.NucleantActivity`` is compiled once for every app, so
        what is per-app reaches it as manifest meta-data rather than as generated
        constants — the same arrangement SDL uses.  MainActivity overrides
        ``getEntryPoint()`` as well, and that wins; the meta-data is what a
        subclass gets for free if it does not.
        """
        activity_meta = {}
        if entrypoint:
            activity_meta["org.nucleantui.entrypoint"] = entrypoint
        if presplash_name:
            activity_meta["org.nucleantui.presplash"] = presplash_name
            activity_meta["org.nucleantui.presplash.type"] = presplash_type or "image"
            activity_meta["org.nucleantui.presplash.color"] = presplash_color or "#FFFFFF"
        activity_meta_lines = "".join(
            f'\n            <meta-data android:name="{k}" android:value="{v}" />'
            for k, v in activity_meta.items()
        )

        perm_lines = "\n".join(
            f'    <uses-permission android:name="android.permission.{p}" />'
            for p in (permissions or ["INTERNET"])
        )

        meta_lines = "".join(
            f'\n        <meta-data android:name="{k}" android:value="{v}" />'
            for k, v in (meta_data or {}).items()
        )

        service_lines = ""
        if services:
            for svc in services:
                fg_type = (
                    f'\n            android:foregroundServiceType="{svc.foreground_service_type}"'
                    if svc.foreground_service_type
                    else ""
                )
                service_lines += f"""
        <service
            android:name=".{svc.name}"
            android:exported="false"
            android:process=":{svc.name.lower()}"{fg_type}>
        </service>"""

        template_path = project_dir / "AndroidManifest.tmpl.xml"

        default_template = DEFAULT_ANDROID_MANIFEST_TEMPLATE
        template_content = _ensure_template(
            template_path, default_template, _MANIFEST_TEMPLATE_VERSION
        )

        manifest_content = template_content.replace("{{ app_name }}", app_name)
        manifest_content = manifest_content.replace("{{ permissions }}", perm_lines)
        manifest_content = manifest_content.replace("{{ meta_data }}", meta_lines)
        manifest_content = manifest_content.replace("{{ services }}", service_lines)
        if "{{ activity_meta_data }}" in manifest_content:
            manifest_content = manifest_content.replace(
                "{{ activity_meta_data }}", activity_meta_lines
            )
        elif activity_meta_lines:
            # A template written before the bootstrap moved into the AAR. The
            # entry point still works (MainActivity overrides getEntryPoint),
            # but anything read only from meta-data — the presplash — will not.
            print(
                "[nucleant] AndroidManifest.tmpl.xml has no {{ activity_meta_data }} "
                "placeholder; add it inside the <activity> tag to configure the "
                "bootstrap (presplash) from the manifest."
            )

        (main_dir / "AndroidManifest.xml").write_text(
            manifest_content, encoding="utf-8"
        )

    # -------------------------------------------------------------------------
    # Icon
    # -------------------------------------------------------------------------

    @staticmethod
    def write_icon(res_dir: Path, icon_src: Path) -> None:
        mipmap_dir = res_dir / "mipmap"
        mipmap_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(icon_src, mipmap_dir / "ic_launcher.png")

    # -------------------------------------------------------------------------
    # MainActivity.java — a subclass of the AAR's NucleantActivity
    # -------------------------------------------------------------------------

    @staticmethod
    def write_main_activity(
        main_dir: Path,
        package_name: str,
        python_abis: list[str] | None = None,
        python_version: str = "3.13",
    ) -> None:
        """The app's Activity.

        ``python_abis``: the app bundles Python (nucleant.toml ``[python]``),
        built for these ABIs. The Activity then also unpacks the Python home
        before it starts the app — see ``_PYTHON_MAIN_ACTIVITY``.

        Generated into the app rather than inherited from a prebuilt AAR: it
        carries the app's own package name, and it is the half an app author is
        most likely to want to read and change.

        ``NucleantSurfaceView`` is *not* generated. Nothing about it is
        app-specific — every callback forwards straight to ``NucleantMain`` — and
        it is the Java half of a contract whose Swift half lives in
        NucleantApplication's ``AndroidSurfaceBridge``. It ships from there, under
        the fixed ``org.nucleantui`` package, and Gradle compiles it out of that
        checkout; see ``_swift_build_tasks``. Keeping the two halves in one place
        is the point: they have to agree, and they used to be a repo apart.

        The whole native side is one library — the app, its framework and
        jextract's JNI bridge all live in libNucleantMain.so — so startup is
        just: load it, give it a surface, call into it.
        """
        java_dir = main_dir / "java" / Path(*package_name.split("."))
        java_dir.mkdir(parents=True, exist_ok=True)

        # Earlier versions generated these into the app's own package. They now
        # ship with NucleantApplication under org.nucleantui, and a stale copy
        # would be compiled alongside — against a NucleantMain class that no
        # longer exists, and as a second NucleantSurfaceView.
        for stale in ("NucleantSurfaceView.java", "NucleantHost.java"):
            leftover = java_dir / stale
            if leftover.is_file():
                leftover.unlink()

        if python_abis:
            (java_dir / "MainActivity.java").write_text(
                _PYTHON_MAIN_ACTIVITY.replace("__PACKAGE__", package_name)
                .replace("__ABIS__", ", ".join(f'"{abi}"' for abi in python_abis))
                .replace("__PYTHON__", f"python{python_version}"),
                encoding="utf-8",
            )
            return

        (java_dir / "MainActivity.java").write_text(f"""\
package {package_name};

import org.nucleantui.AppMain;
import org.nucleantui.NucleantActivity;

/**
 * This app's Activity.
 *
 * <p>Regenerating the project overwrites this file.
 *
 * <p>Everything an Android Nucleant app does at startup — unpacking the Swift
 * packages' resource bundles, creating the surface, the Choreographer loop,
 * the lifecycle forwarding — is {{@link NucleantActivity}}, which ships with
 * NucleantApplication. This subclass supplies the one thing that cannot live
 * there: the call into the app's own Swift.
 *
 * <p>The same shape a kivy app has with {{@code SDLActivity}}. Override any of
 * NucleantActivity's protected hooks here if the app needs more — permissions,
 * billing, a splash of its own — and call {{@code super}}.
 */
public class MainActivity extends NucleantActivity {{

    /**
     * Start the app.
     *
     * <p>{{@code AppMain}} is jextract's class for this app's Swift target, so
     * naming it is only possible from here — NucleantActivity is compiled
     * without it.
     */
    @Override
    protected int startApp(String appPath) {{
        return AppMain.nucleantRunMain(appPath);
    }}
}}
""", encoding="utf-8")


    @staticmethod
    def write_custom_service(
        main_dir: Path,
        package_name: str,
        service_name: str,
        python_version: str,
        entrypoint: str,
        foreground: bool,
        start_type: str = "START_NOT_STICKY",
        notification_title: str | None = "",
        notification_text: str | None = "",
        notification_icon: str = "stat_notify_sync",
    ) -> None:
        java_dir = main_dir / "java" / Path(*package_name.split("."))
        java_dir.mkdir(parents=True, exist_ok=True)

        # Earlier versions generated these into the app's own package. They now
        # ship with NucleantApplication under org.nucleantui, and a stale copy
        # would be compiled alongside — against a NucleantMain class that no
        # longer exists, and as a second NucleantSurfaceView.
        for stale in ("NucleantSurfaceView.java", "NucleantHost.java"):
            leftover = java_dir / stale
            if leftover.is_file():
                leftover.unlink()

        start_type_constant = start_type.upper()
        is_sticky_bool_str = (
            "true" if start_type_constant == "START_STICKY" else "false"
        )
        foreground_str = "true" if foreground else "false"

        title = notification_title or f"{service_name} is running"
        text = notification_text or "Background task active"

        # A stable, unique notification id per service, fixed at generation
        # time so a restart reuses the same notification instead of stacking.
        unique_service_id = (
            zlib.crc32(service_name.lower().encode("utf-8")) % 10000
        ) + 1

        foreground_logic = ""
        if foreground:
            foreground_logic = f"""
        String channelId = "{package_name}.{service_name}";
        NotificationChannel channel = new NotificationChannel(
            channelId,
            "{service_name} Channel",
            NotificationManager.IMPORTANCE_LOW
        );
        NotificationManager manager =
                (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (manager != null) {{
            manager.createNotificationChannel(channel);
        }}

        int iconId = getResources().getIdentifier("{notification_icon}", "drawable", "android");
        if (iconId == 0) {{
            iconId = android.R.drawable.stat_notify_sync;
        }}

        // A title passed in the Intent (started from Python) wins over the
        // generated default, which is what the system's own restart uses.
        String finalTitle = intent.hasExtra("serviceTitle")
                ? intent.getStringExtra("serviceTitle") : "{title}";
        String finalText = intent.hasExtra("serviceDescription")
                ? intent.getStringExtra("serviceDescription") : "{text}";

        Notification notification = new Notification.Builder(this, channelId)
            .setContentTitle(finalTitle)
            .setContentText(finalText)
            .setSmallIcon(iconId)
            .build();

        startForeground({unique_service_id}, notification);

        // Already foregrounded here; stop the base class doing it again.
        intent.putExtra("serviceStartAsForeground", "false");
"""

        content = f"""\
package {package_name};

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Context;
import android.content.Intent;
import android.os.Build;

import org.nucleantui.NucleantService;

public class {service_name} extends NucleantService {{

    @Override
    public int startType() {{
        return {start_type_constant};
    }}

    @Override
    protected int getServiceId() {{
        return {unique_service_id};
    }}

    @Override
    protected Intent getThisDefaultIntent(Context ctx, String pythonServiceArgument) {{
        Intent intent = new Intent(ctx, {service_name}.class);
        intent.putExtra("androidPrivate", ctx.getFilesDir().getAbsolutePath());
        intent.putExtra("serviceEntrypoint", "{entrypoint}");
        intent.putExtra("pythonVersion", "{python_version}");
        intent.putExtra("pythonName", "{service_name.lower()}");
        intent.putExtra("pythonServiceArgument", pythonServiceArgument);

        // Fallbacks for when the system auto-restarts the service and there is
        // no caller to supply them.
        intent.putExtra("serviceTitle", "{title}");
        intent.putExtra("serviceDescription", "{text}");
        intent.putExtra("serviceStartAsForeground", "{foreground_str}");

        return intent;
    }}

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {{
        if (intent == null || intent.getExtras() == null || !intent.hasExtra("serviceEntrypoint")) {{
            intent = getThisDefaultIntent(getApplicationContext(), "");
        }} else {{
            if (!intent.hasExtra("serviceTitle")) {{
                intent.putExtra("serviceTitle", "{title}");
            }}
            if (!intent.hasExtra("serviceDescription")) {{
                intent.putExtra("serviceDescription", "{text}");
            }}
        }}
        {foreground_logic}
        setAutoRestartService({is_sticky_bool_str});

        return super.onStartCommand(intent, flags, startId);
    }}

    /** Start with the generated notification defaults. */
    public static void start(Context ctx, String pythonServiceArgument) {{
        start(ctx, "{notification_icon}", "{title}", "{text}", pythonServiceArgument);
    }}

    /** Start with a caller-supplied icon, title and text. */
    public static void start(Context ctx, String smallIconName, String contentTitle,
                             String contentText, String pythonServiceArgument) {{
        Intent intent = new Intent(ctx, {service_name}.class);
        intent.putExtra("androidPrivate", ctx.getFilesDir().getAbsolutePath());
        intent.putExtra("serviceEntrypoint", "{entrypoint}");
        intent.putExtra("pythonVersion", "{python_version}");
        intent.putExtra("pythonName", "{service_name.lower()}");
        intent.putExtra("serviceTitle", contentTitle);
        intent.putExtra("serviceDescription", contentText);
        intent.putExtra("smallIconName", smallIconName);
        intent.putExtra("pythonServiceArgument", pythonServiceArgument);
        intent.putExtra("serviceStartAsForeground", "{foreground_str}");

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {{
            ctx.startForegroundService(intent);
        }} else {{
            ctx.startService(intent);
        }}
    }}

    public static void stop(Context ctx) {{
        ctx.stopService(new Intent(ctx, {service_name}.class));
    }}
}}
"""
        (java_dir / f"{service_name}.java").write_text(content, encoding="utf-8")
