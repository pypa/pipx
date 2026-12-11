##########
 Examples
##########

Copy-paste command examples. For every flag see the :doc:`CLI reference <cli>`. For step-by-step narratives, follow the
how-to guides linked in each section.

*********
 install
*********

Install from PyPI, optionally pinning the Python version:

.. code-block:: bash

    pipx install pycowsay
    pipx install --python 3.12 pycowsay
    pipx install --fetch-python=missing --python 3.12 pycowsay

Constrain or eagerly upgrade a version spec:

.. code-block:: bash

    pipx install --upgrade 'black>=22,<23'
    pipx install --upgrade --upgrade-strategy eager 'black>=22,<23'

Install extras, include dependency apps, or preinstall build-time packages:

.. code-block:: bash

    pipx install 'black[d]'
    pipx install --include-deps jupyter
    pipx install --preinstall ansible-lint --preinstall mitogen ansible-core

Install from a VCS URL, an archive, or a local project:

.. code-block:: bash

    pipx install git+https://github.com/psf/black
    pipx install git+https://github.com/psf/black.git@branch-name
    pipx install https://github.com/psf/black/archive/18.9b0.zip
    pipx install ./path/to/some-project

Install from a :pep:`723` script or a lock file:

.. code-block:: bash

    pipx install ./script.py
    pipx install --lock pylock.toml .

For a local script, the filename without its extension supplies the command name. A script without the ``.py``
extension needs a path such as ``./script``; a bare ``script`` names the package on the index. The command name must
start and end with an ASCII letter or digit and can contain periods, underscores, and hyphens between them. Use
``--app`` to choose a valid command name for a file such as ``_helper.py``:

.. code-block:: bash

    pipx install --app helper ./_helper.py

Pass arguments through to `pip <https://pip.pypa.io>`_, or install globally for all users:

.. code-block:: bash

    pipx install --pip-args='--pre' poetry
    pipx install --global pycowsay

*****
 run
*****

Run an app in a temporary environment, optionally pinning package or Python version:

.. code-block:: bash

    pipx run pycowsay moo
    pipx run --spec 'pycowsay==0.0.0.2' pycowsay --version
    pipx run --python 3.12 pycowsay moo

Run from a VCS URL or an archive:

.. code-block:: bash

    pipx run git+https://github.com/psf/black.git
    pipx run --spec https://github.com/psf/black/archive/18.9b0.zip black --help

Run a local or remote script, with arguments:

.. code-block:: bash

    pipx run test.py 1 2 3
    pipx run https://example.com/test.py 1 2 3

A bare filename is ambiguous: pipx runs it as a local file when the file exists, otherwise as a `PyPI
<https://pypi.org>`_ package. Force the interpretation with ``--path`` or ``--spec``:

.. code-block:: bash

    pipx run --path test.py         # always a local file
    pipx run --spec test-py test.py # always a PyPI package

A requirement with a version, extras, an environment marker or a direct URL always selects the package, even when the
working directory contains a file with the same name. Use ``--path`` or an explicit relative path to run such a file.

Prefix a relative script path that starts with a dash with ``./``, as in ``pipx run --path ./-helper.py``.

Scripts can declare dependencies with :pep:`723` inline metadata; pipx installs them into the temporary environment. See
:doc:`Run scripts <../how-to/run-scripts>`.

********
 inject
********

Add packages to an existing environment, from the command line or a requirements file:

.. code-block:: bash

    pipx inject ptpython requests pendulum
    pipx inject ptpython --requirement useful-packages.txt

You can combine and repeat the two forms:

.. code-block:: bash

    pipx inject ptpython package-1 package-2 -r extra-1.txt -r extra-2.txt

See :doc:`Inject packages <../how-to/inject-packages>` for the requirements-file format and the ``--include-apps``
option.

******
 list
******

List installed packages and their apps:

.. code-block:: console

    $ pipx list
    venvs are in /home/user/.local/share/pipx/venvs
    apps are exposed on your $PATH at /home/user/.local/bin
    manual pages are exposed at /home/user/.local/share/man
    shell completions are exposed at /home/user/.local/share
       package black 24.3.0, installed using Python 3.12.0
        - black
        - blackd
       package pipx 1.4.3, installed using Python 3.12.0
        - pipx

Text output displays non-printable characters in names and versions as escape sequences. The JSON snapshot stores the
original values.

Use the package filter with any output format:

.. code-block:: bash

    pipx list --short
    pipx list black pipx --short
    pipx list black --outdated
    pipx list --output json > pipx.json

*************
 install-all
*************

Reinstall from a snapshot produced by ``pipx list --output json`` (see :doc:`json-output`). Each environment gets the
interpreter, venv and pip arguments the snapshot recorded unless you pass your own; ``--pip-args`` that name no index
keep the recorded index options, as on ``pipx upgrade`` (see :doc:`../how-to/use-private-index`). A ``--backend`` other
than the recorded one skips the recorded pip arguments with a warning, since they can hold options only the old backend
accepts. pipx translates options with an exact equivalent instead, so the environment still installs from the recorded
index:

=============================== ======================================================
pip                             uv
=============================== ======================================================
``--index-url``, ``-i``         ``--default-index``
``--extra-index-url``           ``--index`` (pipx drops a ``name=`` prefix for pip)
``--find-links``, ``-f``        ``--find-links`` (split on commas for pip)
``--no-index``                  ``--no-index``
``--pre``                       ``--prerelease allow``
``--trusted-host HOST``         ``--allow-insecure-host HOST``
``--constraint``, ``-c``        ``--constraints``
``--keyring-provider``          ``--keyring-provider`` (``disabled`` or ``subprocess``)
(always picks the best match)   ``--index-strategy unsafe-best-match``
=============================== ======================================================

pipx translates a ``pip`` option recorded as an abbreviation ``pip`` accepts, such as ``--index-u``, like its full
spelling. When a recorded index option has no equivalent, such as a `uv <https://docs.astral.sh/uv/>`_
``--index-strategy`` other than ``unsafe-best-match``, an ``--allow-insecure-host`` URL, or ``pip``'s
``--keyring-provider import``, pipx refuses to install that environment rather than fall back to ``PyPI``.

``pip`` searches every index for the best version, while ``uv`` stops at the first index that has the package, so a
``uv`` ``--index`` moved to ``pip`` can pick a newer release from ``PyPI``. Pass ``--pip-args`` that name the index to
replace the recorded options.

An application and its injections can use different package indexes. During a rebuild, pipx selects wheels for named
packages from their respective indexes before installing dependencies. For an unpinned injection, a restore first looks
for its recorded version among the compatible wheels. If none is available, it selects a wheel that satisfies the
original requirement. If the selected packages require incompatible dependency versions, the rebuild stops. Record a
compatible injection version or supply its wheel, then retry.

An unpinned requirement can select an older wheel when a newer release provides only a source distribution. A pin requires a wheel for its exact version. If you
need a source-only release, build its wheel from the original source and supply the local wheel. A local wheel also
works when packages need different connection settings for a remote download. For example, record the wheel with ``pipx inject --force TOOL /path/to/PLUGIN.whl`` and make a new snapshot.
Named packages that share the same index and installer settings can use source distributions during a rebuild.

pipx skips the recorded interpreter, says why, and uses the default Python when that interpreter is gone, sits inside a
virtual environment, or, on Unix, can be changed by another account through the file or a directory above it. Pass
``--python`` to pick one yourself.
Group write permissions count here, as they do for :doc:`recorded installer options <metadata>`.

When restoring a new environment with a recorded interpreter, an incompatible ``Requires-Python`` constraint makes
the restore fail. Pass ``--python`` with a compatible interpreter to override the snapshot for a new environment.
When you pass ``--force``, pipx keeps the existing environment's interpreter. To switch it first, use
``pipx reinstall PACKAGE --python INTERPRETER``.

If a file or broken symlink occupies an environment path, pipx leaves it in place and restores the other environments.
Move the entry out of the way and rerun the command to restore the remaining environment.

Up to eight environments install at once, with their output printed in snapshot order:

.. code-block:: console

    $ pipx install-all pipx.json
    'black' (24.3.0) is already installed. Not
    modifying existing installation in '/home/user/.local/share/pipx/venvs/black'.
    Pass '--force' to force installation, or use
    'pipx upgrade black' to upgrade.
    'pipx' (1.4.3) is already installed. Not
    modifying existing installation in '/home/user/.local/share/pipx/venvs/pipx'.
    Pass '--force' to force installation, or use
    'pipx upgrade pipx' to upgrade.
    $ pipx install-all pipx.json --force
    Installing to existing venv 'black'
      installed package black 24.3.0, installed using Python 3.12.0
      These apps are now available
        - black
        - blackd
    Installing to existing venv 'pipx'
      installed package pipx 1.4.3, installed using Python 3.12.0
      These apps are now available
        - pipx

***************
 upgrade-shared
***************

Upgrade the shared libraries now, instead of waiting for the automatic refresh once they are more than 30 days old:

.. code-block:: bash

    pipx upgrade-shared

*********
 pin
*********

Pin an environment so pipx holds its packages at their current versions until you unpin. See :doc:`Pin packages
<../how-to/pin-packages>`.

Pin only injected packages, leaving the main package upgradable:

.. code-block:: console

    $ pipx pin poetry --injected-only
    pipx pinned 2 packages in venv poetry
      - poetry-plugin-export <current version>
      - poetry-plugin-app <current version>

Unpin the environment so upgrades resume. The output lists only the packages that were pinned:

.. code-block:: console

    $ pipx unpin poetry
    pipx unpinned 2 packages in venv poetry
      - poetry-plugin-export
      - poetry-plugin-app
