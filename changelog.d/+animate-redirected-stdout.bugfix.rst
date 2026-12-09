pipx no longer writes terminal escape codes into standard output when it is redirected to a file or pipe while
``COLUMNS`` is set; the spinner now clears only standard error, where it draws.
