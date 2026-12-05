#!/usr/bin/env python3
# ABOUTME: Count repeated guest MMIO writes delivered by stock QEMU to VFIO.
# ABOUTME: Write one synthetic doorbell and check its final readback.
import ctypes
import mmap
import os
import sys
from pathlib import Path
import time

WRITES = 4096
TOKEN = 0x70105A13


def exchange(bar, controller):
    registers = (ctypes.c_uint32 * 2).from_buffer(bar)
    try:
        for sequence in range(1, WRITES + 1):
            if not controller:
                registers[0] = sequence
            deadline = time.monotonic() + 5
            while registers[0 if controller else 1] != sequence:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Doorbell sequence {sequence} did not arrive")
                time.sleep(0)
            if controller:
                registers[1] = sequence
    finally:
        del registers
    print(f"verified {WRITES} mapped doorbell updates", flush=True)


def main(mapped):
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
            if mapped:
                exchange(bar, controller=False)
                return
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
    if len(sys.argv) == 3 and sys.argv[1] == "controller":
        with open(sys.argv[2], "r+b", buffering=0) as control, mmap.mmap(
            control.fileno(), mmap.PAGESIZE, offset=mmap.PAGESIZE
        ) as bar:
            print(f"controller uid={os.getuid()}", flush=True)
            exchange(bar, controller=True)
    else:
        main(sys.argv[1:] == ["mapped"])
