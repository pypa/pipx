A file where the pipx home or one of its directories belongs now reports a clean error naming the path, instead of
raising a traceback; read-only commands such as ``pipx list`` still run, with the log file falling back as it does for
an unwritable home.
