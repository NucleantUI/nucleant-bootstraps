# nucleant-bootstraps

Project generators used by [NucleantProject](https://github.com/NucleantUI/NucleantProject)
(the `nucleant` CLI). A bootstrap turns a project's `nucleant.toml` into the
native projects each platform builds from. It never resolves a toolchain
itself: the CLI hands it a *delegate* that knows the paths.

Cloned from the `nucleant` bootstrap of ksp-bootstraps; the kivy bootstrap and
the pyproject.toml model were left behind.

## Bootstraps

| name | what it generates |
| --- | --- |
| `nucleantui` (default) | a NucleantUI app on every platform, from one `[swift]` table |

`nucleantui` writes:

- **desktop** — the project's `Package.swift` (one executable target over the
  app's sources), for `swift run` on macOS and Linux;
- **android** — `project_dist/gradle`: a Gradle project whose `MainActivity`
  extends NucleantApplication's `org.nucleantui.NucleantActivity`. It compiles
  the `Android/java` of every package in the Swift graph (NucleantApplication's
  Activity, and any package's Java its Swift calls into), staged after the
  Swift build from the packages SwiftPM resolved. Next to it is the Main Swift Package
  (`project_dist/gradle/swift`) that Gradle cross-compiles per ABI with the
  pinned Swift toolchain and Swift Android SDK, staging `libNucleantMain.so`,
  the Swift runtime (Foundation and Observation included) and the vendored
  native libraries into `jniLibs/<abi>`;
- **apple** — `project_dist/xcode`: an XcodeGen project with one iOS + macOS
  app target over the same sources, modeled on NucleantUI's
  `Examples/xcode/project.yml`.

Other NucleantUI app setups can be added beside it with
`register_bootstrap(name, factory)`.

## Layout

```
src/nucleant_bootstraps/
  bootstrap.py          delegate + bootstrap protocols
  config_models.py      the nucleant.toml shape a bootstrap reads
  bootstraps/nucleantui/
    swift_config.py         [nucleantui] + [swift] parsing, dependencies
    swift_package_files.py  Android Main Swift Package + desktop Package.swift
    gradle_builder.py       Android project
    gradle_build_files.py   Gradle/Kotlin DSL templates and tasks
    xcode_builder.py        XcodeGen project
    spec_merge.py           xcode.yaml overlay
  platforms.py          Python layer: pip platforms per slice
  python/               Python layer: Xcode build phases
```

## The Python layer

A NucleantUI app is pure Swift unless its `nucleant.toml` has
`[python] enabled = true`. Then the config reports `python_enabled` and the
generated projects bundle CPython, carried over from ksp-bootstraps:

- **android** — CPython for Android is staged in `project_dist/gradle/python`.
  libpython is packaged with the app's native libraries, and each ABI's
  `swift build` is given it (`-Xlinker -L…`) for the packages that link
  Python. The standard library and the project's packages
  (`project_dist/gradle/site_packages/<abi>`) are packed into one zip, which
  the generated `MainActivity` unpacks once per install.
- **apple** — the app target links and embeds `Frameworks/Python.xcframework`,
  which is the Python library for every package in the build, and its build
  phases copy the standard library and the project's packages into the app and
  sign them.

In the app, on every platform, the Python home is `python/`:
`python/lib/python3.X` is the standard library and `python/site_packages` the
project's packages. Starting Python is the app's own Swift.

The CLI installs CPython and the packages; a bootstrap only places them.
