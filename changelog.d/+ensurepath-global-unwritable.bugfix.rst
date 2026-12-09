``pipx ensurepath --global`` reports an unwritable system PATH configuration file with a clean error naming the file
and the reason, instead of raising a traceback when the command runs without the permissions it needs.
