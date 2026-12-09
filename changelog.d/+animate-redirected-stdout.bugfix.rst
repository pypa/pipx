pipx no longer writes terminal escape codes into standard output when standard output is redirected to a file or pipe
while standard error is a terminal and ``COLUMNS`` is exported; the spinner now clears only standard error, where it
draws.
