#!/usr/bin/env python3
# ABOUTME: Check the full Kayfabe BAR1 and BAR2 apertures and sparse PRAMIN mapping.
# ABOUTME: Verify in-place PRAMIN replacement follows the controller's source window.

from contextlib import ExitStack
import ctypes
import mmap
from pathlib import Path
import sys
import time

PAGE = mmap.PAGESIZE
PRAMIN_START = 0x700000
PRAMIN_BASE_REGISTER = 0x1700


def word(view, offset=0):
    return ctypes.c_uint32.from_buffer(view, offset).value


def write(view, value, offset=0):
    ctypes.c_uint32.from_buffer(view, offset).value = value


def await_word(view, expected=None, *, different=None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        seen = word(view)
        if (seen == expected) if different is None else (seen != different):
            return
        time.sleep(0.001)
    raise TimeoutError(f"PRAMIN read {seen:#x}, expected {expected}, must differ from {different}")


def main(marker_action=None, marker=None):
    device, = [
        path for path in Path("/sys/bus/pci/devices").iterdir()
        if (path / "vendor").read_text().strip() == "0x1b36"
        and (path / "device").read_text().strip() == "0xf2a0"
    ]
    (device / "enable").write_text("1\n")
    try:
        with ExitStack() as stack:
            def region(bar, length, offset=0):
                resource = stack.enter_context((device / f"resource{bar}").open("r+b"))
                return stack.enter_context(mmap.mmap(resource.fileno(), length, offset=offset))

            config_page = PRAMIN_BASE_REGISTER // PAGE * PAGE
            config = region(0, PAGE, config_page)
            window = region(0, PAGE, PRAMIN_START)
            if marker_action:
                write(config, 0x1800, PRAMIN_BASE_REGISTER - config_page)
                views = (window, region(1, PAGE), region(3, PAGE))
                for index, view in enumerate(views):
                    expected = marker + index
                    if marker_action == "write":
                        write(view, expected)
                    await_word(view, expected)
                print(f"PASS: {marker_action} PRAMIN, BAR1 and BAR2 markers {marker:#x} to {marker + 2:#x}")
                return

            for bar, size in ((1, 128 << 20), (3, 32 << 20)):
                print(f"Opening PCI BAR{bar}", flush=True)
                first = region(bar, PAGE)
                last = region(bar, PAGE, size - PAGE)
                print(f"Writing PCI BAR{bar}", flush=True)
                write(first, 0x67391000 + bar)
                write(last, 0x51927000 + bar)
                if word(first) != 0x67391000 + bar or word(last) != 0x51927000 + bar:
                    raise RuntimeError(f"PCI BAR{bar} did not retain independent words")
                print(f"PCI BAR{bar} first and last pages passed ({size} bytes)")
            timer = region(0, PAGE, 0x9000)
            usermode = region(0, PAGE, 0xBB0000)
            before = word(timer, 0x400)
            user_before = word(usermode, 0x80)
            time.sleep(0.01)
            if word(timer, 0x400) == before or word(usermode, 0x80) == user_before:
                raise RuntimeError("A2000 timer did not advance on both guest offsets")
            print("PASS: live A2000 timer advanced through both guest aliases", flush=True)
            print("Writing PRAMIN scratch", flush=True)
            write(window, 0x766302A1)
            print("Repointing PRAMIN at the first framebuffer range", flush=True)
            write(config, 0x1800, PRAMIN_BASE_REGISTER - config_page)
            await_word(window, different=0x766302A1)
            write(window, 0x302601AB)
            write(config, 0x1810, PRAMIN_BASE_REGISTER - config_page)
            await_word(window, different=0x302601AB)
            write(window, 0x9ED3207A)
            write(config, 0x1800, PRAMIN_BASE_REGISTER - config_page)
            await_word(window, 0x302601AB)
            write(config, 0x1810, PRAMIN_BASE_REGISTER - config_page)
            await_word(window, 0x9ED3207A)
            print("PASS: full BAR1/BAR2 apertures and live PRAMIN remapping")
    finally:
        (device / "enable").write_text("0\n")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        action, marker = sys.argv[1:]
        if action not in ("write", "read"):
            raise ValueError(f"Invalid marker action {action}")
        main(action, int(marker, 0))
