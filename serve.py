"""Statický server nad site/ (jako GitHub Pages):  .venv/Scripts/python serve.py [--port 8000]"""
import sys

from izochrony.__main__ import main

if __name__ == "__main__":
    main(["serve", *sys.argv[1:]])
