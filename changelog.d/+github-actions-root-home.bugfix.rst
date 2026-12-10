Fresh Linux root containers in GitHub Actions can install apps when ``/github/home`` fails pipx's permission
check. With implicit storage paths, pipx uses ``.pipx-github-actions`` in root's account home.
