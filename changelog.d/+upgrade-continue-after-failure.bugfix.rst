``pipx upgrade`` with several packages now upgrades the rest when one fails, and reports the finished upgrades next to
the failure in both its text and ``--output json``. It used to stop at the first failure without listing them. In
``--output json``, a package that fails to upgrade is reported as ``package_upgrade_failed`` with its environment, as
``upgrade-all`` does, instead of ``pipx_error``.
