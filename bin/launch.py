"""Entry point used by the npm package (``bin/100xprism-factory.js``).

The npm package ships the pure-Python source under ``src/``. Running this file
puts ``bin/`` (a directory this package owns) at ``sys.path[0]`` rather than the
caller's working directory, then loads ``prism_factory`` from the bundled
``src/`` so a same-named package in the user's repo cannot shadow it.
"""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from prism_factory.cli import main  # noqa: E402

main()
