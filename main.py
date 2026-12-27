#!/usr/bin/env python3
"""Offline sandbox entrypoint: copy PREDICTED.json to /output/.

The live bot (bot.py) runs outside the sandbox on the entrant's machine.
No network, no secrets here.
"""
import os
import shutil


def main():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "PREDICTED.json")
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(src, "/output/PREDICTED.json")
    print("PREDICTED.json copied to /output/PREDICTED.json")


if __name__ == "__main__":
    main()
