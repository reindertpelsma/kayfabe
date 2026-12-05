#!/usr/bin/env python3
# ABOUTME: Read a real Kayfabe boot register through the synthetic PCI attachment.
# ABOUTME: Verify that a trapped write reaches Kayfabe and changes its readback.

import ctypes
import mmap
from pathlib import Path
import time

device, = [
    path for path in Path("/sys/bus/pci/devices").iterdir()
    if (path / "vendor").read_text().strip() == "0x1b36"
    and (path / "device").read_text().strip() == "0xf2a0"
]
(device / "enable").write_text("1\n")
try:
    with (device / "resource0").open("r+b") as resource, mmap.mmap(
        resource.fileno(), mmap.PAGESIZE
    ) as bar:
        boot, scratch = (ctypes.c_uint32.from_buffer(bar, offset) for offset in (0, 4))
        try:
            if boot.value in (0, 0xFFFFFFFF):
                raise RuntimeError("Kayfabe boot register was not published")
            print(f"Initial BAR0 boot word {boot.value:#010x}")
            delayed = 0
            for sequence in range(1, 257):
                value = 0x5872A900 + sequence
                scratch.value = value
                delayed += scratch.value != value
                deadline = time.monotonic() + 5
                while scratch.value != value:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Trapped write {value:#010x} did not reach the shadow")
                    time.sleep(0.001)
            print(f"Immediate read returned the prior word for {delayed}/256 writes")
            print("PASS: stock QEMU reads Kayfabe's BAR0 shadow and forwards trapped writes")
        finally:
            del boot, scratch
finally:
    (device / "enable").write_text("0\n")
