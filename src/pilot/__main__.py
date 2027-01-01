# SPDX-License-Identifier: Apache-2.0
"""Allow ``python -m pilot``."""

import sys

from pilot.cli.main import main

sys.exit(main())
