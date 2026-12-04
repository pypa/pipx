``pipx list --outdated`` and the update check in ``pipx upgrade-all`` now pass proxy, certificate, timeout, and retry
options to pip. Previously the check could connect directly to an index configured to use a proxy.
