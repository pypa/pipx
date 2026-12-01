``pipx manifest sync`` and ``pipx install --upgrade`` refuse to update an existing environment with unreadable or
missing metadata, preserving the installation when its recorded package index cannot be recovered.
