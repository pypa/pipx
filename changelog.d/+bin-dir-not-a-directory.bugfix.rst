``pipx list`` reports the environments instead of raising ``NotADirectoryError`` when ``PIPX_BIN_DIR`` names a file
rather than a directory. Nothing is exposed there, so each environment lists its apps as missing.
