``pipx run --spec PKG APP`` now runs the ``APP`` console script even when a file named ``APP`` exists in the working
directory, instead of the package's ``pipx.run`` entry point named after the package.
