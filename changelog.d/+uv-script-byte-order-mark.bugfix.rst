``pipx run`` with the uv backend installs the dependencies of a local script whose inline metadata directly follows a
UTF-8 byte order mark, instead of ignoring them. If the script has uv settings or a uv lockfile, pipx asks you to save
it without the mark.
