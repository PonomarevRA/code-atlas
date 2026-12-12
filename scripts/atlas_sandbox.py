"""Entry point for a source installation. Run with the trusted Atlas interpreter and -I."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from atlas.sandbox_launcher import main

if __name__ == '__main__':
    main()
