``pipx run`` now runs a local script whose path stringifies to a leading dash (for example ``./-q`` or
``-q``) instead of treating that name as an interpreter or uv option.
