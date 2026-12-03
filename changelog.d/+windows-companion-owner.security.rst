On Windows, pipx no longer exposes an ``APP-script.py`` or ``APP.exe.manifest`` that another distribution installed
beside an app, which put a dependency's file in ``PIPX_BIN_DIR`` without ``--include-deps``.
