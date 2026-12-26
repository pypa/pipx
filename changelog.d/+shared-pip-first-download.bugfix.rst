Under the pip backend, retry the shared ``pip`` download on the next command when the first one fails. pipx kept the
interpreter's bundled ``pip`` instead and refused every later install because that copy was too old.
