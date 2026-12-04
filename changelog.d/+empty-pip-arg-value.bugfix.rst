``pipx install-all`` keeps a recorded index when translating pip args for another backend after an option with an
empty attached value, such as ``--allow-insecure-host=``. The empty value took the next option as its value, so
``--default-index URL`` was dropped and the package installed from the default index.
