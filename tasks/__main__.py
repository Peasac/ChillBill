"""Dump tasks as JSON Lines: ``python -m tasks [--n 300] [--seed 0] [--out FILE]``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from tasks.generator import generate_tasks


def main(argv: list[str] | None = None) -> int:
    """Write one ``TaskSpec`` JSON object per line to stdout or a file."""
    parser = argparse.ArgumentParser(prog="python -m tasks", description=__doc__)
    parser.add_argument("--n", type=int, default=300, help="number of tasks")
    parser.add_argument("--seed", type=int, default=0, help="generator seed")
    parser.add_argument("--out", type=Path, help="output file (default: stdout)")
    args = parser.parse_args(argv)

    text = "".join(
        t.model_dump_json() + "\n" for t in generate_tasks(args.n, args.seed)
    )
    if args.out is None:
        sys.stdout.write(text)
    else:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
