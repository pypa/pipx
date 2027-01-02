from __future__ import annotations

from pipx.constants import TEMP_VENV_EXPIRATION_THRESHOLD_DAYS, WINDOWS
from pipx.emojis import HAZARD

__lazy_modules__ = [
    "dataclasses",
    "datetime",
    "hashlib",
    "hmac",
    "json",
    "packaging.requirements",
    "packaging.utils",
    "pathlib",
    "pipx.backends",
    "pipx.backends.registry",
    "pipx.cache_key",
    "pipx.commands.common",
    "pipx.commands.run_uv",
    "pipx.options",
    "pipx.package_specifier",
    "pipx.paths",
    "pipx.redact",
    "pipx.requires_python",
    "pipx.script",
    "pipx.subprocess_runner",
    "pipx.trash",
    "pipx.util",
    "pipx.venv",
    "pipx.wrap",
    "secrets",
    "shlex",
    "shutil",
    "tempfile",
    "urllib.parse",
]

import datetime as dt
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import sys
import tempfile
import urllib.parse
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from shutil import which
from typing import TYPE_CHECKING, Final, NamedTuple, NoReturn

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pipx.backends import PIP, UV
from pipx.backends.registry import resolve_backend_name
from pipx.cache_key import read_or_create_secret
from pipx.commands.common import package_name_from_spec
from pipx.commands.run_uv import (
    prepare_uv_tool_fallback_args,
    run_script_via_uv_run,
    run_via_uv_tool_run,
)
from pipx.options import ExposureOptions
from pipx.package_specifier import (
    absolute_path_pip_args,
    assert_single_pip_cutoff,
    changeable_by_others,
    installer_source_environment,
    looks_like_requirement,
    raw_install_index_args,
    resolve_local_path,
    split_path_extras,
    uses_uv_no_cache,
    uv_index_names,
)
from pipx.paths import CTX
from pipx.redact import redact_url_credentials
from pipx.requires_python import interpreter_for, unsatisfied_by_interpreter
from pipx.script import ScriptMetadata, download_script, local_script, read_script_file, read_script_metadata
from pipx.subprocess_runner import exec_app, run_pypackage_bin
from pipx.trash import rmdir
from pipx.util import (
    PipxError,
    cli_operand_path,
    get_pypackage_bin_path,
    get_venv_paths,
    mkdir_managed,
    owner_only_file_lock,
)
from pipx.venv import Venv, VenvContainer
from pipx.wrap import pipx_wrap

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from pipx.constants import FetchPythonOptions
    from pipx.options import RunOptions
    from pipx.pipx_metadata_file import PackageInfo

_LOGGER: Final[logging.Logger] = logging.getLogger(__name__)

_VENV_EXPIRED_FILENAME: Final[str] = "pipx_expired_venv"
_COMMAND_LINE_INDENT: Final[re.Pattern[str]] = re.compile(r"^([ \t]*)[^ \t\n]", re.MULTILINE)
_UV_REQUIREMENT_VARIABLE: Final[re.Pattern[str]] = re.compile(r"\$\{([A-Z0-9_]+)\}")


def run(app: str, options: RunOptions, *, spec: str | None) -> NoReturn:
    """Run an app from a package in a temporary or cached environment, replacing the current process.

    :param app: the app name, or the requirement, script or URL that provides it.
    :param options: the options of the run.
    :param spec: the package spec to install, derived from the app when None.
    """
    package_name, infer_app_name = _run_app_name(app, spec, pypackages=options.lookup.pypackages)

    # the resolved backend only picks the route, uv tool run or a venv; the venv still gets the CLI and environment
    # values apart, so it attributes the backend to the right source
    resolved_backend, _ = resolve_backend_name(cli_value=options.backend.cli, env_value=options.backend.env)
    # uv cannot discover inferred app names or pipx.run entry points before installing the package.
    use_uvx: Final[bool] = (
        resolved_backend == UV
        and not options.lookup.pypackages
        and not options.interpreter.python_args
        and not infer_app_name
        and _can_use_uvx_for_spec(app, spec)
    )

    if (
        spec is None
        and not options.lookup.pypackages
        and (content := maybe_script_content(app, is_path=options.lookup.is_path)) is not None
    ):
        _run_script(
            content,
            options,
            resolved_backend=resolved_backend,
            script_source=Path(app) if isinstance(content, Path) else None,
        )
    if use_uvx and all(_uv_tool_preserves_requirement(dependency) for dependency in options.dependencies):
        run_via_uv_tool_run(package_name if spec is None else app, spec if spec is not None else app, options)
    run_package(
        package_name,
        spec if spec is not None else app,
        _uv_tool_fallback_options(options) if use_uvx else options,
        infer_app_name=infer_app_name,
        resolved_backend=resolved_backend,
        uv_tool_fallback=use_uvx,
    )


def _run_app_name(app: str, spec: str | None, *, pypackages: bool) -> tuple[str, bool]:
    if spec is not None or pypackages:
        if Path(app).name != app or app in {"", ".."}:
            option = "--pypackages" if pypackages else "--spec"
            msg = f"{option} requires an app name without a directory."
            raise PipxError(msg)
        return app, False

    try:
        name = Requirement(app).name
        is_source = False
    except InvalidRequirement:
        name = app
        # A project directory names an installation source. Its app comes from the installed entry points.
        is_source = (
            "/" in app
            or os.sep in app
            or (":" not in app and not looks_like_requirement(app) and Path(app).expanduser().is_dir())
        )
    normalized: Final[str] = canonicalize_name(name)
    return normalized, is_source or normalized != name


def _can_use_uvx_for_spec(app: str, spec: str | None) -> bool:
    if spec is None:
        return True
    try:
        return app == canonicalize_name(Requirement(spec).name)
    except InvalidRequirement:
        return False


def maybe_script_content(app: str, *, is_path: bool) -> str | Path | None:
    """Return the script that an app names, or None when the app is not a script.

    :param app: the app name, a path or a URL.
    :param is_path: whether the app was given as a path.
    :returns: the script path, the script content for a named pipe, or None.
    :raises PipxError: when a path is missing, a pipe cannot be read, or a URL does not end with ``.py``.
    """
    app_path: Final[Path] = Path(app)
    try:
        parsed: Final[urllib.parse.ParseResult] = urllib.parse.urlparse(app)
        if not is_path and looks_like_requirement(app):
            Requirement(app)
            return None
        if not is_path and split_path_extras(app)[1]:
            return None
    except ValueError:
        msg = f"Unable to parse package spec: {redact_url_credentials(app)}"
        raise PipxError(msg) from None
    if not is_path and parsed.scheme in {"http", "https"} and not parsed.netloc:
        msg = f"Unable to parse package spec: {redact_url_credentials(app)}"
        raise PipxError(msg)
    local_path: Final[bool] = is_path or not parsed.scheme or bool(app_path.drive)
    if local_path and app_path.is_file():
        return app_path
    # a named pipe yields its content once, so read it here for both the metadata check and the interpreter
    if local_path and app_path.is_fifo():
        return read_script_file(app_path)

    if is_path:
        msg = f"The specified path {app} does not exist"
        raise PipxError(msg)

    if not local_path and not _is_vcs_url(app):
        # match on the URL path so a query string such as ``script.py?raw=1`` is still recognised
        if not parsed.path.lower().endswith(".py"):
            msg = """
                pipx will only execute apps from the internet directly if they
                end with '.py'. To run a package from another URL, use
                'pipx run --spec URL BINARY'.
                """
            raise PipxError(msg)
        _LOGGER.info("Detected url. Downloading and executing as a Python file.")

        return download_script(app)

    return None


def _is_vcs_url(value: str) -> bool:
    try:
        scheme: Final[str] = urllib.parse.urlparse(value).scheme
    except ValueError:
        return False
    vcs, separator, _ = scheme.partition("+")
    return bool(separator) and vcs in {"bzr", "git", "hg", "svn"}


def _run_script(
    content: str | Path,
    options: RunOptions,
    *,
    resolved_backend: str,
    script_source: Path | None,
) -> NoReturn:
    try:
        metadata: Final[ScriptMetadata | None] = read_script_metadata(content)
    except ValueError as error:
        msg = f"Invalid inline script metadata: {error}"
        raise PipxError(msg) from error
    requirements = None if metadata is None else list(metadata.dependencies)

    if options.dependencies:
        if metadata is None:
            # a plain script has no requirements list for ``--with`` to extend
            msg = (
                "--with packages can only be applied to scripts with PEP 723 inline metadata "
                "(`# /// script` block). Add the dependencies to the script's metadata or run "
                "via `pipx run --spec`."
            )
            raise PipxError(msg)
        requirements = [*metadata.dependencies, *options.dependencies]

    cooldown_days: Final[int | None] = options.cooldown.days
    native_script, options = (
        _uv_script_route(script_source, metadata, options)
        if resolved_backend == UV and metadata is not None
        else (None, options)
    )
    if native_script is not None and cooldown_days and metadata is not None and metadata.has_uv_cutoff_overrides:
        msg = "Inline uv package or index upload cutoffs conflict with a pipx cooldown. Remove those cutoffs."
        raise PipxError(msg)

    # uv treats the --python pipx hands it as an explicit request and runs a script on it even when requires-python
    # rules it out, so pipx settles the interpreter for both backends
    python: Final[str] = (
        options.interpreter.python
        if metadata is None or metadata.requires_python is None
        else _interpreter_for_script(
            metadata.requires_python,
            options.interpreter.python,
            options.interpreter.fetch_python,
            python_flag_passed=options.interpreter.python_flag_passed,
        )
    )
    if native_script is not None:
        # uv keys the environment on the path alone, so changed options need a different environment.
        script_venv_dir: Final[Path] = _get_temporary_venv_path(
            ["--script-v2", str(native_script)],
            python,
            absolute_path_pip_args(options.pip_args, Path.cwd(), uv_run=True),
            options.venv_args,
            UV,
            cooldown_days=cooldown_days,
        )
        with _running_script_venv(
            script_venv_dir, use_cache=options.use_cache, refresh=options.refresh
        ) as run_venv_dir:
            run_script_via_uv_run(
                native_script,
                run_venv_dir,
                replace(options, interpreter=replace(options.interpreter, python=python)),
                script_dependencies=requirements,
            )
    # URL and named-pipe content has no path on disk to hand to ``uv run --script``
    if (
        resolved_backend == UV
        and metadata is not None
        and script_source is None
        and not options.interpreter.python_args
    ):
        _LOGGER.warning(
            pipx_wrap(
                f"""
                {HAZARD}  Script content is not a local file; building a
                pipx-managed venv via the uv backend instead of `uv run
                --script`. The uv cache and uv-managed Python features
                will not apply to this run.
                """,
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )

    if not requirements:
        _exec_script(Path(python), content, options.app_args, options.interpreter.python_args)

    _run_managed_script(content, requirements, options, python=python, resolved_backend=resolved_backend)


def _uv_script_route(
    source: Path | None, metadata: ScriptMetadata, options: RunOptions
) -> tuple[Path | None, RunOptions]:
    if source is None:
        if metadata.has_uv_settings:
            msg = "Save the script to a file so uv can apply its inline settings."
            raise PipxError(msg)
        return None, options
    script: Final[Path] = source.resolve()
    lock: Final[Path] = script.with_name(f"{script.name}.lock")
    needs_uv: Final[bool] = metadata.has_uv_settings or lock.is_file()
    if options.dependencies:
        if needs_uv:
            msg = (
                "--with cannot preserve inline uv settings or a uv script lockfile. "
                "Declare the extra dependencies in the script and run it without --with."
            )
            raise PipxError(msg)
        # uv installs --with in a separate layer. Pipx resolves it together with the script's dependencies.
        return None, options
    if options.interpreter.python_args and not needs_uv:
        return None, options
    # uv looks for the block at the start of a line and reads the mark as a character on the first one
    if metadata.follows_byte_order_mark:
        if needs_uv:
            msg = (
                "uv ignores script metadata after a byte order mark. "
                f"Save {script} without the mark so uv can apply its inline settings or lockfile."
            )
            raise PipxError(msg)
        return None, _uv_tool_fallback_options(options)
    # uv looks for the lock even if it does not exist yet.
    if changeable_by_others(lock) is not None:
        msg = f"uv needs a script lock location only you can change. Move {script} to a private directory."
        raise PipxError(msg)
    return script, options


def _interpreter_for_script(
    requires_python: str, python: str, fetch_python: FetchPythonOptions, *, python_flag_passed: bool
) -> str:
    if (constraint := unsatisfied_by_interpreter(requires_python, python)) is None:
        return python
    if python_flag_passed:
        msg = (
            f"The script requires Python {requires_python}, which the interpreter chosen with --python does not "
            f"satisfy. Pass a matching --python, or drop --python to let pipx pick one."
        )
        raise PipxError(msg)
    return interpreter_for(constraint, fetch_python)


def _get_temporary_venv_path(  # ruff:ignore[too-many-parameters]  # all inputs feed the cache-key digest; a struct would only relocate them
    requirements: list[str],
    python: str,
    pip_args: list[str],
    venv_args: list[str],
    backend: str,
    *,
    cooldown_days: int | None,
) -> Path:
    # The installer also reads its index, find-links and similar settings from the environment, more of them than a list
    # could track: pip takes PIP_ followed by any option name or alias, in any case, with - or _. So every PIP_*/UV_*
    # variable counts except these, which tune timeouts, retries, parallelism, output and the cache, or are set by
    # `uv run` for its children. pipx compares names as pip sees them: upper case with _ for -.
    prefix, unkeyed = (
        (
            "UV_",
            {
                "UV_CACHE_DIR",
                "UV_CONCURRENT_BUILDS",
                "UV_CONCURRENT_CACHE_READS",
                "UV_CONCURRENT_DOWNLOADS",
                "UV_CONCURRENT_INSTALLS",
                "UV_HTTP_CONNECT_TIMEOUT",
                "UV_HTTP_RETRIES",
                "UV_HTTP_TIMEOUT",
                "UV_NO_CACHE",
                "UV_NO_PROGRESS",
                "UV_REQUEST_TIMEOUT",
                "UV_RUN_RECURSION_DEPTH",
            },
        )
        if backend == UV
        else (
            "PIP_",
            {
                "PIP_CACHE_DIR",
                "PIP_DISABLE_PIP_VERSION_CHECK",
                "PIP_LOCAL_LOG",
                "PIP_LOG",
                "PIP_LOG_FILE",
                "PIP_NO_CACHE_DIR",
                "PIP_NO_COLOR",
                "PIP_NO_INPUT",
                "PIP_NO_PYTHON_VERSION_WARNING",
                "PIP_NO_WARN_CONFLICTS",
                "PIP_NO_WARN_SCRIPT_LOCATION",
                "PIP_PROGRESS_BAR",
                "PIP_QUIET",
                "PIP_RESUME_RETRIES",
                "PIP_RETRIES",
                "PIP_ROOT_USER_ACTION",
                "PIP_TIMEOUT",
                "PIP_VERBOSE",
            },
        )
    )
    # pip and uv (or requests, keyring and platformdirs for them) also read these, and each can change which config file
    # loads, which server answers, which certificate they trust or which credentials they send. HOME and USERPROFILE
    # locate config files too, but another home means another user, whose default pipx home already differs.
    tool_env: Final[set[str]] = {
        "ALL_PROXY",
        "APPDATA",
        "AWS_ACCESS_KEY_ID",
        "AWS_CONFIG_FILE",
        "AWS_DEFAULT_REGION",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_SHARED_CREDENTIALS_FILE",
        "CURL_CA_BUNDLE",
        "HF_TOKEN",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NETRC",
        "NO_PROXY",
        "PYTHON_KEYRING_BACKEND",
        "PYX_API_KEY",
        "PYX_AUTH_TOKEN",
        "REQUESTS_CA_BUNDLE",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "SSL_CLIENT_CERT",
        "SYSTEMDRIVE",
        "WIN_PD_OVERRIDE_APPDATA",
        "WIN_PD_OVERRIDE_COMMON_APPDATA",
        "XDG_CONFIG_DIRS",
        "XDG_CONFIG_HOME",
    }
    installer_env: Final[list[tuple[str, str]]] = sorted(
        (name, value)
        for name, value in os.environ.items()
        if ((normalized := name.upper().replace("-", "_")).startswith(prefix) and normalized not in unkeyed)
        or normalized in tool_env
    )
    source_dir = Path.cwd()
    if backend == UV:
        index_options, source_dir = raw_install_index_args(pip_args, source_dir, backend=UV)
        installer_env.extend(("index-option", option) for option in index_options)
        # uv can select a local directory ahead of its configured names.
        installer_env.extend(
            ("index-directory", str(path.resolve()))
            for name in uv_index_names(pip_args)
            if (path := source_dir / name).exists()
        )
    installer_env.extend(
        (name, value) for name, value in installer_source_environment(backend, source_dir).items() if value is not None
    )
    # Preserve list and field boundaries so different invocations cannot reuse the same digest input. Only the truncated
    # digest leaves this function, so proxy URLs and tokens in the environment never reach the cache path or the logs.
    key: Final[bytes] = json.dumps([
        requirements,
        python,
        pip_args,
        venv_args,
        backend,
        cooldown_days,
        installer_env,
    ]).encode()
    # other accounts can list the cache, so an unkeyed digest would let them test guesses at a token against a name
    secret_path: Final[Path] = Path(CTX.venv_cache) / ".run-key"
    try:
        secret = read_or_create_secret(secret_path)
    except OSError as error:
        # a cache pipx cannot write to can still serve the entries already in it, so name them the way it always did
        _LOGGER.debug("Cannot use %s (%s), so run cache names are not keyed with a secret", secret_path, error)
        secret = None
    digest = hashlib.sha256(key) if secret is None else hmac.new(secret, key, hashlib.sha256)
    return Path(CTX.venv_cache) / digest.hexdigest()[:15]


@contextmanager
def _running_script_venv(
    venv_dir: Path, *, use_cache: bool, refresh: bool, initialize: Callable[[Path], Path] | None = None
) -> Generator[Path]:
    # on Windows exec_app waits for the script, so holding the cache lock across it would block every concurrent run of
    # this script, including one the script starts itself; a lock file of each run's own lets those through while
    # keeping a wipe or an expiry sweep away from an environment a script still runs in
    run_venv_dir = venv_dir
    with _locked_venv_cache(venv_dir):
        if _in_use(venv_dir) and (refresh or not use_cache):
            if refresh and venv_dir.is_dir():
                # the next run to find the environment idle rebuilds it
                (venv_dir / _VENV_EXPIRED_FILENAME).touch()
            running = None
        else:
            _prepare_venv_cache(venv_dir, use_cache=use_cache, refresh=refresh)
            if initialize is not None:
                run_venv_dir = initialize(venv_dir)
            (
                running := owner_only_file_lock(venv_dir.with_name(f".{venv_dir.name}.run-{secrets.token_hex(8)}.lock"))
            ).acquire()
    if running is None:
        _LOGGER.info("Another run uses the cached venv %s, so this run builds one of its own", venv_dir)
        private_venv_dir: Final[Path] = venv_dir.with_name(f"{venv_dir.name}-{secrets.token_hex(4)}")
        try:
            yield initialize(private_venv_dir) if initialize is not None else private_venv_dir
        finally:
            rmdir(private_venv_dir)
        return
    try:
        yield run_venv_dir
    finally:
        running.release()
        Path(running.lock_file).unlink(missing_ok=True)


@contextmanager
def _locked_venv_cache(venv_dir: Path) -> Generator[None, None, None]:
    from filelock import Timeout  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    venv_container: Final[VenvContainer] = VenvContainer(CTX.venv_cache)
    for cached_venv_dir in sorted(venv_container.iter_venv_dirs()):
        if cached_venv_dir == venv_dir:
            continue
        # Purging expired venvs is opportunistic housekeeping, so skip any a concurrent run holds rather than block on
        # it; on Windows an in-use cache would keep the lock held for the whole install and stall every other run.
        lock = venv_container.venv_lock(cached_venv_dir)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            continue
        try:
            _remove_expired_venv(cached_venv_dir)
        finally:
            lock.release()
    with venv_container.venv_lock(venv_dir):
        _remove_expired_venv(venv_dir)
        yield


def _remove_expired_venv(venv_dir: Path) -> None:
    if not venv_dir.is_dir():
        return
    age: Final[float] = dt.datetime.now(tz=dt.UTC).timestamp() - venv_dir.stat().st_ctime
    if (
        age > 60 * 60 * 24 * TEMP_VENV_EXPIRATION_THRESHOLD_DAYS or (venv_dir / _VENV_EXPIRED_FILENAME).exists()
    ) and not _in_use(venv_dir):
        _LOGGER.info("Removing expired venv %s", venv_dir)
        rmdir(venv_dir)


def _in_use(venv_dir: Path) -> bool:
    from filelock import Timeout  # ruff:ignore[import-outside-top-level]  # pulls in asyncio, slows startup

    in_use = False
    for lock_file in venv_dir.parent.glob(f".{venv_dir.name}.run-*.lock"):
        lock = owner_only_file_lock(lock_file)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            in_use = True
            continue
        # the run that held it has ended or, on POSIX, handed its process over to uv
        lock.release()
        lock_file.unlink(missing_ok=True)
    return in_use


def _prepare_venv_cache(venv_dir: Path, *, use_cache: bool, refresh: bool) -> None:
    if (use_cache and not refresh) or not venv_dir.exists():
        return
    _LOGGER.info("%s cached venv %s", "Refreshing" if refresh else "Removing", venv_dir)
    rmdir(venv_dir)


def _exec_script(
    python_path: Path,
    content: str | Path,
    app_args: list[str],
    python_args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> NoReturn:
    if isinstance(content, Path):
        exec_app([python_path, *python_args, cli_operand_path(content), *app_args], env=env)
    # The interpreter still needs the caller's stdin, and POSIX exec replaces pipx before it could clean up a path.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="") as source:
        source.write(content)
        source.seek(0)
        if WINDOWS:
            # Reopening a Windows delete-on-close file requires sharing delete access.
            operand = f"__import__('os').open({source.name!r}, __import__('os').O_TEMPORARY)"
        else:
            descriptor = source.fileno()
            os.set_inheritable(descriptor, True)  # ruff:ignore[boolean-positional-value-in-call]  # positional-only
            operand = str(descriptor)
        # Python 3.14's -c removes a shared margin. Without a margin even blank lines in string literals stay intact.
        dedent = ""
        if margin := _command_indent(content):
            dedent = (
                "if __import__('sys').version_info >= (3, 14):\n"
                f"    _pipx_text = '\\n'.join(line[{margin}:] if line.strip(' \\t') else '' "
                "for line in _pipx_text.split('\\n'))\n"
            )
        bootstrap = (
            f"with open({operand}, encoding='utf-8', newline='') as _pipx_stream:\n"
            "    _pipx_text = _pipx_stream.read()\n"
            "del _pipx_stream\n"
            f"{dedent}"
            "exec(compile(globals().pop('_pipx_text'), '<string>', 'exec'))"
        )
        exec_app([python_path, "-P", *python_args, "-c", bootstrap, *app_args], env=env)


def _command_indent(content: str) -> int:
    indents = _COMMAND_LINE_INDENT.findall(content)
    width = 0
    for first, last in zip(min(indents, default=""), max(indents, default=""), strict=False):
        if first != last:
            break
        width += 1
    return width


def _run_managed_script(
    content: str | Path, requirements: list[str], options: RunOptions, *, python: str, resolved_backend: str
) -> NoReturn:
    if resolved_backend == PIP:
        assert_single_pip_cutoff(options.pip_args, options.cooldown.days)
    script_requirements, cache_requirements = _prepare_script_requirements(
        requirements, len(options.dependencies), use_uv=resolved_backend == UV
    )
    # keyed on the requirements rather than the script name, so scripts that need the same packages share one
    # environment; read_script_metadata normalizes them so spacing differences do not split the cache
    pip_args: Final[list[str]] = absolute_path_pip_args(options.pip_args, Path.cwd(), uv_run=resolved_backend == UV)
    venv_dir: Final[Path] = _get_temporary_venv_path(
        # Older cache entries may still be in use and have a different layout.
        ["--managed-script-v2", *cache_requirements],
        python,
        pip_args,
        options.venv_args,
        resolved_backend,
        cooldown_days=options.cooldown.days,
    )

    def install_dependencies(cache_dir: Path) -> Path:
        for ready in cache_dir.glob("venv-*.ready"):
            if (cached := ready.with_suffix("")).is_dir():
                _LOGGER.info("Reusing cached venv %s", cached)
                return cached
        mkdir_managed(cache_dir)
        # An installer can outlive pipx. A retry must use a path the earlier installer never received.
        run_venv_dir: Final[Path] = Path(tempfile.mkdtemp(prefix="venv-", dir=cache_dir))
        venv: Final[Venv] = Venv(run_venv_dir, python=python, verbose=options.verbose, backend=options.backend)
        venv.check_upgrade_shared_libs(pip_args=pip_args, verbose=options.verbose)
        install_args = list(pip_args)
        if resolved_backend == UV and options.refresh and "--refresh" not in install_args:
            install_args.append("--refresh")
        if resolved_backend == UV and not options.use_cache and not uses_uv_no_cache(install_args):
            install_args.append("--no-cache")
        try:
            venv.create_venv(options.venv_args, pip_args)
            venv.install_unmanaged_packages(script_requirements, install_args, cooldown_days=options.cooldown.days)
            run_venv_dir.with_suffix(".ready").touch(exist_ok=False)
        except (OSError, PipxError, KeyboardInterrupt):
            # expire the cache so the next run reinstalls the requirements instead of reusing a broken venv
            (cache_dir / _VENV_EXPIRED_FILENAME).touch()
            raise
        return run_venv_dir

    with _running_script_venv(
        venv_dir,
        use_cache=options.use_cache,
        refresh=options.refresh,
        initialize=install_dependencies,
    ) as run_venv_dir:
        bin_path, python_path, _ = get_venv_paths(run_venv_dir)
        env: Final[dict[str, str] | None] = (
            {
                **os.environ,
                "PATH": os.pathsep.join((str(bin_path), os.environ.get("PATH", os.defpath))),
                "VIRTUAL_ENV": str(run_venv_dir),
            }
            if resolved_backend == UV and isinstance(content, Path) and not options.interpreter.python_args
            else None
        )
        _exec_script(python_path, content, options.app_args, options.interpreter.python_args, env=env)


def _prepare_script_requirements(
    requirements: list[str], extra_count: int, *, use_uv: bool
) -> tuple[list[str], list[str]]:
    installer_requirements: Final[list[str]] = []
    cache_requirements: Final[list[str]] = []
    for index, spec in enumerate(requirements):
        expanded = _UV_REQUIREMENT_VARIABLE.sub(_uv_requirement_variable, spec) if use_uv else spec
        # Let uv expand remote URLs so credentials substituted from the environment stay out of the command line.
        resolved: Final[str] = (
            _resolve_script_extra(spec, expanded)
            if index >= len(requirements) - extra_count or expanded != spec
            else spec
        )
        installer_requirements.append(resolved)
        if use_uv and resolved != spec:
            expanded = _UV_REQUIREMENT_VARIABLE.sub(_uv_requirement_variable, resolved)
        cache_requirements.append(json.dumps((resolved, expanded)))
    return installer_requirements, cache_requirements


def _uv_requirement_variable(match: re.Match[str]) -> str:
    name: Final[str] = match[1]
    if name in os.environ:
        return os.environ[name]
    return str(Path.cwd()) if name == "PROJECT_ROOT" else match[0]


def _resolve_script_extra(spec: str, expanded: str) -> str:
    try:
        requirement: Final[Requirement] = Requirement(spec)
    except InvalidRequirement:
        return resolved if (resolved := resolve_local_path(expanded)) != expanded else spec
    if requirement.url is None:
        return resolve_local_path(spec)
    if (
        spec != expanded
        and "PROJECT_ROOT" not in os.environ
        and requirement.url.startswith((
            "file://${PROJECT_ROOT}",
            "file:///${PROJECT_ROOT}",
        ))
    ):
        requirement.url = f"{Path.cwd().as_uri()}{requirement.url.partition('${PROJECT_ROOT}')[2]}"
        return str(requirement)
    with suppress(ValueError):
        # Expand only the URL for classification, since its value can contain whitespace.
        expanded_url: Final[str] = (
            _UV_REQUIREMENT_VARIABLE.sub(_uv_requirement_variable, requirement.url)
            if spec != expanded
            else requirement.url
        )
        location: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(expanded_url)
        drive: Final[str] = os.path.splitdrive(expanded_url)[0]
        if (
            not location.netloc
            and (location.scheme in {"", "file"} or drive)
            and not (location.scheme == "file" and location.path.startswith("/"))
        ):
            local_path: Final[Path] = Path(urllib.parse.unquote(expanded_url if drive else location.path)).expanduser()
            if not local_path.is_absolute() or (spec != expanded and "${PROJECT_ROOT}" in requirement.url):
                uri: Final[urllib.parse.SplitResult] = urllib.parse.urlsplit(local_path.resolve().as_uri())
                requirement.url = urllib.parse.urlunsplit((
                    uri.scheme,
                    uri.netloc,
                    uri.path,
                    location.query,
                    location.fragment,
                ))
                return str(requirement)
    return spec


def _uv_tool_preserves_requirement(spec: str) -> bool:
    if "," not in spec:
        return True
    try:
        requirement: Final[Requirement] = Requirement(spec)
    except InvalidRequirement:
        return False
    # uv recognizes comma-separated extras and bounds, but also splits commas in URLs and markers.
    return "," not in (requirement.url or "") and "," not in str(requirement.marker or "")


def run_package(  # ruff:ignore[too-many-parameters]  # The uv tool fallback also controls local lookup and PATH.
    app: str,
    package_or_url: str,
    options: RunOptions,
    *,
    infer_app_name: bool,
    resolved_backend: str,
    uv_tool_fallback: bool = False,
) -> NoReturn:
    """Run an app of a package in a temporary or cached environment, replacing the current process.

    :param app: the app name.
    :param package_or_url: the package spec or URL to install.
    :param options: the options of the run.
    :param infer_app_name: whether the app name is inferred from the package.
    :param resolved_backend: the backend that installs the package.
    :param uv_tool_fallback: preserve the lookup and PATH behavior of a native uv tool run.
    :raises PipxError: when the app cannot run, such as with ``--pypackages`` and no local bin directory.
    """
    if not infer_app_name and not options.lookup.no_path_check and (app_path := which(app)):
        _LOGGER.warning(
            pipx_wrap(
                f"""
                {HAZARD}  {app} is already on your PATH and installed at
                {app_path}. Downloading and running anyway.
                """,
                subsequent_indent=" " * 4,
                stream=sys.stderr,
            )
        )

    if not infer_app_name and not uv_tool_fallback and (pypackage_bin_path := get_pypackage_bin_path(app)).is_file():
        if options.interpreter.python_args:
            msg = "--python-args cannot run applications from __pypackages__."
            raise PipxError(msg)
        _LOGGER.info("Using app in local __pypackages__ directory at '%s'", pypackage_bin_path)
        run_pypackage_bin(pypackage_bin_path, options.app_args)
    if options.lookup.pypackages:
        msg = f"""
            '--pypackages' flag was passed, but '{get_pypackage_bin_path(app)}' was
            not found. See https://github.com/cs01/pythonloc to learn how to
            install here, or omit the flag.
            """
        raise PipxError(msg)

    app, app_filename = _app_names(app)
    if resolved_backend == PIP:
        assert_single_pip_cutoff(options.pip_args, options.cooldown.days)

    # ``--with`` packages share this venv, so they belong in its key, else ``pipx run foo`` and
    # ``pipx run --with bar foo`` would share one cache dir; the installer resolves local paths against the working
    # directory, so the key does too
    installer_dependencies, cache_dependencies = _prepare_script_requirements(
        list(options.dependencies), len(options.dependencies), use_uv=resolved_backend == UV
    )
    pip_args: Final[list[str]] = absolute_path_pip_args(options.pip_args, Path.cwd(), uv_run=resolved_backend == UV)
    venv_dir: Final[Path] = _get_temporary_venv_path(
        [
            str(script) if (script := local_script(package_or_url)) is not None else resolve_local_path(package_or_url),
            *cache_dependencies,
        ],
        options.interpreter.python,
        pip_args,
        options.venv_args,
        resolved_backend,
        cooldown_days=options.cooldown.days,
    )

    with _locked_venv_cache(venv_dir):
        _prepare_venv_cache(venv_dir, use_cache=options.use_cache, refresh=options.refresh)
        venv = Venv(venv_dir, backend=options.backend)
        cached: Final[PackageInfo] = venv.pipx_metadata.main_package
        if infer_app_name and cached.package is not None:
            app, app_filename = _app_names(cached.package)
        cache_has_app = (not infer_app_name or cached.package is not None) and venv.has_app(
            app, app_filename, app_inferred=infer_app_name
        )
        if not cache_has_app and infer_app_name and cached.package is not None and len(cached.resources.apps) == 1:
            app, app_filename = _app_names(cached.resources.apps[0])
            cache_has_app = venv.has_app(app, app_filename, app_inferred=True)
        if cache_has_app:
            _LOGGER.info("Reusing cached venv %s", venv_dir)
        else:
            _LOGGER.info("venv location is %s", venv_dir)
            venv, app, app_filename = _prepare_venv(
                venv_dir,
                package_or_url,
                (app, app_filename),
                replace(
                    options,
                    dependencies=installer_dependencies,
                    pip_args=pip_args if resolved_backend == UV else options.pip_args,
                ),
                infer_app_name=infer_app_name,
            )
        venv.run_app(
            app,
            app_filename,
            options.app_args,
            python_args=options.interpreter.python_args,
            app_inferred=infer_app_name,
            env={**os.environ, "PATH": os.pathsep.join((str(venv.bin_path), os.environ.get("PATH", os.defpath)))}
            if uv_tool_fallback
            else None,
        )


def _app_names(app: str) -> tuple[str, str]:
    if not WINDOWS:
        return app, app
    # apps recorded in the venv metadata carry the .exe stub suffix, so drop it before re-appending
    name: Final[str] = app[: -len(".exe")] if app.lower().endswith(".exe") else app
    _LOGGER.info("Assuming app is %r (Windows only)", app_filename := f"{name}.exe")
    return name, app_filename


def _prepare_venv(
    venv_dir: Path,
    package_or_url: str,
    app_names: tuple[str, str],
    options: RunOptions,
    *,
    infer_app_name: bool,
) -> _PreparedVenv:
    app, app_filename = app_names
    pip_args: Final[list[str]] = options.pip_args
    venv: Final[Venv] = Venv(
        venv_dir, python=options.interpreter.python, verbose=options.verbose, backend=options.backend
    )
    venv.check_upgrade_shared_libs(pip_args=pip_args, verbose=options.verbose)

    if venv.pipx_metadata.main_package.package is not None:
        package_name = venv.pipx_metadata.main_package.package
    else:
        # a spec without a distribution name costs a throwaway venv here, so resolve it on the requested backend
        package_name = package_name_from_spec(
            package_or_url,
            options.interpreter.python,
            pip_args=pip_args,
            verbose=options.verbose,
            backend=options.backend,
            cooldown_days=options.cooldown.days,
        )

    if infer_app_name:
        app, app_filename = _app_names(package_name)

    install_flags: Final[list[str]] = (
        [
            flag
            for flag, enabled in (("--refresh", options.refresh), ("--no-cache", not options.use_cache))
            if enabled and (not uses_uv_no_cache(pip_args) if flag == "--no-cache" else flag not in pip_args)
        ]
        if venv.backend_name == UV
        else []
    )
    try:
        venv.create_venv(options.venv_args, pip_args, override_shared=package_name == "pip")
        venv.install_package(
            package_name=package_name,
            package_or_url=package_or_url,
            pip_args=pip_args,
            # Pass resolved extras as requirements alongside the app so the installer can evaluate their markers.
            install_only_pip_args=[*install_flags, *options.dependencies],
            exposure=ExposureOptions(),
            is_main_package=True,
            cooldown_days=options.cooldown.days,
        )
    except (OSError, PipxError, KeyboardInterrupt):
        # a half-built venv has no record of its backend, so the next run must start from scratch; a missing app below
        # leaves a complete venv the next correct command can reuse
        if venv_dir.is_dir():
            (venv_dir / _VENV_EXPIRED_FILENAME).touch()
        raise

    if not venv.has_app(app, app_filename, app_inferred=infer_app_name):
        apps: Final[list[str]] = venv.pipx_metadata.main_package.resources.apps
        if app == package_name and len(apps) == 1:
            app, app_filename = _app_names(apps[0])
            print(f"NOTE: running app {app!r} from {package_name!r}")  # ruff:ignore[print]  # user-facing CLI output
        else:
            spec: Final[str] = redact_url_credentials(package_or_url)
            app_lines: Final[str] = "\n    ".join(
                f"{name} - usage: {_shell_command(['pipx', 'run', '--spec', spec, name])} [arguments?]" for name in apps
            )
            msg = (
                f"'{app}' executable script not found in package '{package_name}'.\n"
                f"Available executable scripts:\n    {app_lines}"
            )
            raise PipxError(msg, wrap_message=False)

    if not options.use_cache:
        # the next run's cache sweep removes a venv built without the cache
        (venv_dir / _VENV_EXPIRED_FILENAME).touch()

    return _PreparedVenv(venv, app, app_filename)


def _shell_command(args: list[str]) -> str:
    if WINDOWS:
        # cmd.exe does not treat single quotes as quoting, so Windows gets double quotes where a shell needs them
        return " ".join(arg if shlex.quote(arg) == arg else '"{}"'.format(arg.replace('"', '\\"')) for arg in args)
    return shlex.join(args)


class _PreparedVenv(NamedTuple):
    venv: Venv
    app: str
    app_filename: str


def _uv_tool_fallback_options(options: RunOptions) -> RunOptions:
    pip_args: Final[list[str]] = prepare_uv_tool_fallback_args(options)
    return replace(
        options,
        pip_args=pip_args,
        refresh=options.refresh or "--upgrade" in pip_args,
        use_cache=options.use_cache and not uses_uv_no_cache(pip_args),
    )


__all__ = [
    "maybe_script_content",
    "run",
    "run_package",
]
