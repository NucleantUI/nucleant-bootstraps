"""The Python layer, carried over from ksp-bootstraps.

A NucleantUI app is pure Swift unless its nucleant.toml says ``[python]
enabled = true``; then it bundles CPython. These modules are what the
bootstraps need for that on Apple platforms — the XcodeGen build phases that
install the standard library and ``site_packages`` into the app and sign
them. Nothing imports them unless a project's config reports
``python_enabled``.
"""
