#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Log an instrument's reply to a CSV file at regular intervals.

    python3 examples/log_readings.py --addr 3 --query ':FETCH:FREQ?' --every 1 readings.csv

Stop it with Ctrl-C, or give --count."""
import argparse
import csv
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from ni_gpib_usb import Adapter, AdapterDead, GpibError, parse_address

p = argparse.ArgumentParser(description="Log an instrument's reply to a CSV file at regular intervals.")
p.add_argument("--addr", type=parse_address, required=True, help="GPIB address")
p.add_argument("--query", required=True, help="what to send for each reading")
p.add_argument("--every", type=float, default=1, help="seconds between readings (default 1)")
p.add_argument("--count", type=int, help="stop after this many")
p.add_argument("--ready-bit", type=int, help="16 for IEEE 488.2 instruments")
p.add_argument("file", help="added to if it exists")
args = p.parse_args()

try:
    with Adapter() as bus, open(args.file, "a", newline="") as f:
        bus.take_bus()
        device = bus.instrument(*args.addr, ready_bit=args.ready_bit)
        rows = csv.writer(f)
        if f.tell() == 0:
            rows.writerow(("time_utc", "reply", "error"))
        due, done = time.monotonic(), 0
        while args.count is None or done < args.count:
            now, reply, error = datetime.now(timezone.utc), "", ""
            try:
                reply = device.query(args.query)
            except AdapterDead:
                raise
            except GpibError as e:
                error = str(e)
            rows.writerow((now.isoformat(timespec="milliseconds"), reply, error))
            f.flush()
            done += 1
            due = max(due + args.every, time.monotonic())
            if args.count is None or done < args.count:
                time.sleep(max(0, due - time.monotonic()))
except KeyboardInterrupt:
    pass
except GpibError as e:
    sys.exit(f"log_readings: {e}")
