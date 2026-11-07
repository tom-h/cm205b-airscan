"""Fixed, argument-free privileged command for gray300 acquisition."""

import sys

from .helper import run_mode_helper

GREYSCALE_HELPER_COMMAND = (
    "/usr/bin/sudo",
    "-n",
    "/usr/local/libexec/cm205b-airscan-greyscale-acquire",
)


def main() -> int:
    return run_mode_helper("gray300", argv=sys.argv[1:], output=sys.stdout.buffer)


if __name__ == "__main__":
    raise SystemExit(main())
