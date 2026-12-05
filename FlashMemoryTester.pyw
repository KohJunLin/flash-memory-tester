"""Entry point: double-click to run with Python, or build the .exe with build.ps1."""
import sys

from flashtester.app import main

if __name__ == "__main__":
    main(sys.argv[1:])
