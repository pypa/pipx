``pipx install`` no longer reports a manual page as available when another environment already exposes that page name.
pip hardlinks files out of its wheel cache, so the second environment copy could be the same inode as the first one,
while the exposed link still pointed into the first environment.
