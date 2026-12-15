"""Allow ``python -m eoeg`` to invoke the EOEG-Agent CLI."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
