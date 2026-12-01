A repeated ``pipx run`` that reuses its cached environment now runs the ``pipx.run`` entry point named after the
package, as the first run did, instead of the package's only console script.
