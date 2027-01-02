Fix ``pipx`` refusing to install in Termux on Android because another account can change ``/data/data``. pipx now trusts
folders that belong to Android's own ``system`` account.
