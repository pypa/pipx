``pipx interpreter list``, ``prune``, and ``upgrade`` resolve ``source_interpreter`` paths before matching them
against standalone Python builds, so environments created under symlinked ``PIPX_HOME`` or unnormalized paths stay
associated with their standalone build.
