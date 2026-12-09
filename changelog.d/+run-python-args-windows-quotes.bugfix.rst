On Windows, ``pipx run --python-args`` and a quoted ``pipx runpip`` command line now drop the quotes around each
argument: ``-W "ignore:some message"`` reaches Python and ``list --format 'freeze'`` reaches pip without the quotes.
Arguments split on spaces, tabs and line breaks. Double quotes and backslashes follow the Microsoft C runtime rule,
where 2n backslashes before ``"`` become n and the quote opens or closes, and 2n+1 become n and a literal ``"``;
backslashes before a ``"`` that closes a quoted word stay as typed, so ``"C:\My Dir\"`` keeps its trailing backslash. A
single quote opens a quote at the start of a word or right after an ``=`` that isn't part of ``==``, ``!=``, ``<=`` or
``>=`` and closes at the next single quote, so ``C:\Users\O'Brien`` and ``pycache_prefix='C:\My Cache'`` both work. A
single-quoted value can't hold an apostrophe, ``\"`` right before a space ends the quote, and a ``"`` in unquoted code
acts as a quote, so write ``-c 'print(" ")'`` instead of ``-c "print(\" \")"`` and ``-c 'print("hi")'`` instead of
``-c print("hi")``. An unclosed quote in a ``pipx runpip`` command line now reports ``invalid pip arguments`` instead of
a traceback, on every platform.
