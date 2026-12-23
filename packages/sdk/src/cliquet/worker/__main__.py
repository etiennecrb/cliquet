"""`python -m cliquet.worker <folder>`: the worker process of one version of an app."""

import sys

from . import main

if __name__ == "__main__":
    sys.exit(main())
