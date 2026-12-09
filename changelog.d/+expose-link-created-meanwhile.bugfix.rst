``pipx install`` and other commands that expose resources no longer crash with ``FileExistsError`` when another task or
pipx run creates the same link after pipx found the name free; pipx treats the name as taken.
