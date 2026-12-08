``pipx expose`` and ``pipx unexpose`` now write ``pipx_metadata.json`` before creating or removing exposed links so
a metadata write failure leaves existing links unchanged, and ``pipx expose`` skips rewriting metadata when an
environment is already exposed.
