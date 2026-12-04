Keep an environment when pipx rolls back a failed command while its ``venvs`` directory is on a different filesystem
from the pipx home: pipx now copies the backup across instead of failing after deleting the environment, and keeps the
backup in the trash until the environment is back if the copy fails.
