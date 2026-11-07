"""Fixed, argument-free privileged command for preview acquisition."""

import sys

from .helper import run_mode_helper


def main() -> int:
    return run_mode_helper("preview", argv=sys.argv[1:], output=sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
