#!/usr/bin/env python3
# ABOUTME: Verify one guest DMA page through unprivileged CUDA on the host.
# ABOUTME: Keep the same guest page allocated until the round trip completes.
import ctypes as c
import fcntl
import mmap
import os
import struct
import sys
import time

SIZE = mmap.PAGESIZE
SENT = bytes((index * 17 + 11) % 251 for index in range(SIZE))
RETURNED = b"\xb7" * SIZE
PIN_PAGE = (1 << 30) | (8 << 16) | (ord("K") << 8) | 0x20


def view_address(view):
    return c.addressof(c.c_char.from_buffer(view))


def guest():
    with mmap.mmap(-1, SIZE, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS) as view:
        view[:] = SENT
        address = view_address(view)
        libc = c.CDLL(None, use_errno=True)
        if libc.mlock(c.c_void_p(address), c.c_size_t(SIZE)):
            raise OSError(c.get_errno(), "mlock")
        try:
            with open("/proc/self/pagemap", "rb", buffering=0) as pagemap:
                entry, = struct.unpack("Q", os.pread(pagemap.fileno(), 8, address // SIZE * 8))
            pfn = entry & ((1 << 55) - 1)
            if not (entry >> 63) or pfn == 0:
                raise RuntimeError("Guest pagemap did not return a present page")
            print(f"iova={pfn * SIZE:#x}", flush=True)
            deadline = time.monotonic() + 75
            while view[:] != RETURNED:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Guest page did not receive the complete GPU pattern")
                time.sleep(0.01)
            print(f"guest verified {SIZE} GPU-written bytes", flush=True)
        finally:
            libc.munlock(c.c_void_p(address), c.c_size_t(SIZE))


def cuda_check(view):
    cuda = c.CDLL("libcuda.so.1")

    def call(symbol, *args):
        result = getattr(cuda, symbol)(*args)
        if result:
            error = c.c_char_p()
            cuda.cuGetErrorName(result, c.byref(error))
            raise RuntimeError(f"{symbol}: {result} {error.value}")

    call("cuInit", 0)
    device = c.c_int()
    call("cuDeviceGet", c.byref(device), 0)
    context = c.c_void_p()
    call("cuCtxCreate_v2", c.byref(context), 8, device)
    src = c.c_void_p(view_address(view))
    address = c.c_uint64()
    buffer = c.c_uint64()
    size = c.c_size_t(SIZE)
    try:
        call("cuMemHostRegister_v2", src, size, 2)
        try:
            call("cuMemHostGetDevicePointer_v2", c.byref(address), src, 0)
            call("cuMemAlloc_v2", c.byref(buffer), size)
            try:
                call("cuMemcpyDtoD_v2", buffer, address, size)
                observed = c.create_string_buffer(SIZE)
                call("cuMemcpyDtoH_v2", observed, buffer, size)
                if observed.raw != SENT:
                    raise RuntimeError("GPU read did not match the guest pattern")
                print(f"GPU read {SIZE} guest bytes from the mapped DMA page", flush=True)
                call("cuMemsetD8_v2", buffer, 0xB7, size)
                call("cuMemcpyDtoD_v2", address, buffer, size)
                call("cuCtxSynchronize")
                if view[:] != RETURNED:
                    raise RuntimeError("GPU write did not reach the mapped DMA page")
                print(f"GPU wrote {SIZE} guest bytes through its mapped pointer", flush=True)
            finally:
                call("cuMemFree_v2", buffer)
        finally:
            call("cuMemHostUnregister", src)
            print("CUDA host registration released", flush=True)
    finally:
        call("cuCtxDestroy_v2", context)


def host(device, iova):
    with open(device, "r+b", buffering=0) as fd:
        fcntl.ioctl(fd, PIN_PAGE, struct.pack("Q", iova))
        with mmap.mmap(fd.fileno(), SIZE) as view:
            if view[:] != SENT:
                raise RuntimeError("CPU read of the pinned page did not match the guest pattern")
            print(f"UID {os.getuid()} verified VFIO page at IOVA {iova:#x}", flush=True)
            cuda_check(view)


if __name__ == "__main__":
    if sys.argv[1:] == ["guest"]:
        guest()
    elif len(sys.argv) == 4 and sys.argv[1] == "host":
        host(sys.argv[2], int(sys.argv[3], 0))
    else:
        sys.exit("Usage: dma_probe.py guest | host DEVICE IOVA")
