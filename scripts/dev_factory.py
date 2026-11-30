#!/usr/bin/env python3
"""Run Factory from this checkout in development mode.

Loads ``src/`` from the same checkout even when an installed
``100xprism-factory`` is on ``PATH`` or importable, keeps state under
``<Factory state root>/dev/<checkout key>/`` (outside the checkout), and only
allows local intake and draft actions.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
SRC = CHECKOUT / "src"


def _load_checkout_package():
    # Drop any previously imported installed copy and put this checkout first.
    for name in [m for m in sys.modules if m == "prism_factory" or m.startswith("prism_factory.")]:
        del sys.modules[name]
    sys.path.insert(0, str(SRC))
    import prism_factory

    loaded = Path(prism_factory.__file__).resolve()
    if SRC.resolve() not in loaded.parents:
        raise SystemExit(f"dev_factory: loaded {loaded} instead of the checkout at {SRC}")
    return prism_factory


def main(argv: list[str] | None = None) -> int:
    _load_checkout_package()
    from prism_factory import cli
    from prism_factory.context import DEV, Context, dev_context
    from prism_factory.errors import FactoryError
    from prism_factory.prereq import require_docker
    from prism_factory.store import provision_sqlite

    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        ctx = dev_context(CHECKOUT)
        sys.stderr.write(f"factory-dev: development mode, source root {CHECKOUT}\n")
        if not ctx.database_path.exists():
            # First use: verify Docker before creating any state, then create
            # and migrate this checkout's own SQLite database.
            require_docker()
            ctx.state_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(ctx.state_dir, 0o700)
            report = provision_sqlite(ctx.database_path)
            sys.stderr.write(f"factory-dev: created development database {report['path']} "
                             f"(schema v{report['schema_version']})\n")
    except FactoryError as exc:
        fallback = Context(mode=DEV, source_root=CHECKOUT)
        sys.stderr.write(f"error [{exc.code}]: {exc.message}\n")
        cli.emit(cli.envelope(fallback, "error", exc.code, message=exc.message, **exc.details))
        return exc.exit_code
    return cli.run(argv, ctx)


if __name__ == "__main__":
    sys.exit(main())
