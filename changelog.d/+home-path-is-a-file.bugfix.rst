When a file blocks a directory that pipx needs to create, pipx reports the path and suggests moving the file.
Read-only commands such as ``pipx list`` can use the platform log directory if a file blocks the configured log path.
