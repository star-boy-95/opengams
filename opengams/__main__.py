"""Enable `python3 -m opengams` invocation."""

from opengams.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
