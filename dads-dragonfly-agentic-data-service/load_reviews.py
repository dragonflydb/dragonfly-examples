#!/usr/bin/env python3
# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Load Musical_Instruments_5.json (one JSON record per line) into Dragonfly."""

import argparse
import json
import sys

from dragonfly_client import DEFAULT_URI, connect

DATA_FILE = "../data/Musical_Instruments_5.json"
KEY_PREFIX = "review"
BATCH_SIZE = 500


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-U", "--uri", default=DEFAULT_URI,
        help="DragonflyDB connection URI, e.g. redis://host:6379 or "
             "rediss://user:pass@host:6385 for TLS (default: %(default)s)",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    r = connect(args.uri)

    pipe = r.pipeline(transaction=False)
    count = 0
    with open(DATA_FILE) as f:
        for i, line in enumerate(f):
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            key = f"{KEY_PREFIX}:{i}"
            pipe.json().set(key, "$", record)
            count += 1
            if count % BATCH_SIZE == 0:
                pipe.execute()
                pipe = r.pipeline(transaction=False)

    pipe.execute()
    print(f"Loaded {count} records into Dragonfly.")


if __name__ == "__main__":
    sys.exit(main())
