``pipx reinstall-all`` and other commands that expose resources no longer crash when another task or pipx run changes an
exposed link while pipx checks it; pipx warns and skips it.
