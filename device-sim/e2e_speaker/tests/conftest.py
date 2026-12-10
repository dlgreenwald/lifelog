import sys
from pathlib import Path

# make the standalone analyze.py importable from these tests
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
