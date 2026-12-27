#!/usr/bin/env python3
"""Entrypoint: publish the bind receipt as /output/PREDICTED.json."""
import json
import os
import shutil


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "PREDICTED.json")
    with open(src) as fh:
        payload = json.load(fh)
    assert set(payload) >= {"handle", "order", "receipt"}, payload.keys()
    os.makedirs("/output", exist_ok=True)
    shutil.copyfile(src, "/output/PREDICTED.json")
    print(f"wrote /output/PREDICTED.json for handle {payload['handle']}")


if __name__ == "__main__":
    main()
