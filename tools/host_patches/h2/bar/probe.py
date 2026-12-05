#!/usr/bin/env python3
# ABOUTME: Observe VFIO page replacement through one persistent guest BAR mapping.
# ABOUTME: Report each completed read to the host test runner.
import argparse
import mmap
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pages", nargs="+", choices=("scratch", "a", "b"))
    args = parser.parse_args()
    devices = [
        path
        for path in Path("/sys/bus/pci/devices").iterdir()
        if (path / "vendor").read_text().strip() == "0x1b36"
        and (path / "device").read_text().strip() == "0xf2a0"
    ]
    if len(devices) != 1:
        parser.error(f"Expected one H2 PCI device, found {len(devices)}")

    device = devices[0]
    (device / "enable").write_text("1\n")
    pages = {"scratch": 0, "a": 0x5A, "b": 0xA5}
    try:
        with (device / "resource1").open("rb") as resource, mmap.mmap(
            resource.fileno(), mmap.PAGESIZE, access=mmap.ACCESS_READ
        ) as bar:
            previous = None
            for step, name in enumerate(args.pages, start=1):
                value = pages[name]
                deadline = time.monotonic() + 25
                while bar[0] != value:
                    observed = bar[0]
                    if observed not in (previous, value):
                        raise RuntimeError(f"Step {step} observed unexpected byte {observed:#04x}")
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Step {step} did not see {name}")
                    time.sleep(0.001)
                if bar[:] != bytes([value]) * mmap.PAGESIZE:
                    raise RuntimeError(f"Step {step} did not see one complete {name} page")
                print(f"{step} {name}", flush=True)
                previous = value
    finally:
        (device / "enable").write_text("0\n")


if __name__ == "__main__":
    main()
