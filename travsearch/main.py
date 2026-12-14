# SPDX-FileCopyrightText: TravSearch | Copyright (c) 2026 Travis L. Seymour, PhD <nogard@ucsc.edu>
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import sys
from pathlib import Path

from .gui import run_gui

os.environ.setdefault("QT_LOGGING_RULES", "qt.text.font.db=false")


def main() -> None:
    """Entry point for the travsearch application."""
    # Use command line argument if provided, otherwise fall back to cwd
    if len(sys.argv) > 1:
        arg = Path(sys.argv[1])
        if arg.is_dir():
            initial = str(arg)
        elif arg.is_file():
            initial = str(arg.parent)
        else:
            initial = str(Path.cwd())
    else:
        initial = str(Path.cwd())
    run_gui(initial_location=initial)


if __name__ == "__main__":
    main()
