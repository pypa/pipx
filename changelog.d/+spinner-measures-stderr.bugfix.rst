The progress spinner now shows when standard output is redirected but standard error is still a terminal, and fits
the width of that terminal; pip and uv progress bars that pipx forwards to standard error now fit that terminal
too. On Windows the spinner hides and restores the cursor of the console standard error writes to.
