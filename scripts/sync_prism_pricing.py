"""Refresh Factory's standalone pricing module from the 100xprism source."""

import argparse
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prism-root", type=Path, default=root.parent / "100xprism")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    source = (args.prism_root / "scripts" / "pricing.py").read_bytes()
    target = root / "src" / "prism_factory" / "_prism_pricing.py"
    if args.check:
        if not target.exists() or target.read_bytes() != source:
            parser.exit(1, "Factory pricing differs from 100xprism. Run scripts/sync_prism_pricing.py.\n")
    else:
        target.write_bytes(source)


if __name__ == "__main__":
    main()
