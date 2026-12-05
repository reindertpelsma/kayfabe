#!/usr/bin/env python3
# ABOUTME: Count repeated guest MMIO writes delivered by stock QEMU to VFIO.
# ABOUTME: Write one synthetic doorbell and check its final readback.
import ctypes
import mmap
from pathlib import Path
import time

WRITES = 4096
TOKEN = 0x70105A13


def main():
    device, = [
        path
        for path in Path("/sys/bus/pci/devices").iterdir()
        if (path / "vendor").read_text().strip() == "0x1b36"
        and (path / "device").read_text().strip() == "0xf2a0"
    ]
    (device / "enable").write_text("1\n")
    try:
        with (device / "resource0").open("r+b") as resource, mmap.mmap(
            resource.fileno(), mmap.PAGESIZE
        ) as bar:
            register = ctypes.c_uint32.from_buffer(bar)
            try:
                start = time.monotonic_ns()
                for _ in range(WRITES):
                    register.value = TOKEN
                elapsed = time.monotonic_ns() - start
                if register.value != TOKEN:
                    raise RuntimeError("Doorbell register did not return the written value")
                print(f"{WRITES} 32-bit doorbell writes in {elapsed} ns")
            finally:
                del register
    finally:
        (device / "enable").write_text("0\n")


if __name__ == "__main__":
    main()
