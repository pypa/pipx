With ``--output json``, the error messages of ``pipx install``, ``pipx inject`` and ``pipx interpreter upgrade``, and
of any error a command does not report itself, no longer wrap to the terminal width or keep the indentation of their
source, and the message of a failed ``pipx inject`` install ends with the pip or uv error output, as ``pipx install``
does. ``pipx reinstall``, ``pipx upgrade-all``, the interrupted-repair path of ``pipx upgrade`` and ``pipx interpreter
upgrade`` keep that installer output on its own lines, in the terminal and in JSON.
