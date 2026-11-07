"""Fixed, argument-free privileged command for rgb600 acquisition."""

import sys

from .helper import run_mode_helper


def main() -> int:
    return run_mode_helper("rgb600", argv=sys.argv[1:], output=sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
