"""PyInstaller entry point for the standalone macOS engine bundle.

Synchronized playback starts its publishers with the ``spawn`` start method.
A frozen executable re-runs this script for each child, so
``freeze_support()`` must run before the CLI parses ``argv``.
"""

import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()

    from vcam.cli import main

    main()
