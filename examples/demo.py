"""CLI demo: fees, holds, market buy, stop-limit trigger, ticker/candles.

Run from the repo root:  python3 examples/demo.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cli import run_demo

if __name__ == "__main__":
    sys.exit(run_demo())
