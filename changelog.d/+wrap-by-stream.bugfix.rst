pipx now wraps each message to the width of the terminal it is printed on. Warnings and errors on standard error no
longer wrap at 80 columns when standard output is redirected to a file or pipe, and ``pipx uninject --output json``
error messages no longer contain line breaks.
