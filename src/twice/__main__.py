"""Lets `python -m twice` do the same as the `twice` command."""

import sys

from twice.cli import main

sys.exit(main())
