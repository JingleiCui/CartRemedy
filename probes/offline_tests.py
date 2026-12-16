"""Execute the offline suite while rejecting non-loopback Python connections."""

import sys

from network_guard import restrict_network


def main():
    restrict_network(allow_loopback=True)
    import pytest

    return pytest.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
