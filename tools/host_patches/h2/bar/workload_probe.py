#!/usr/bin/env python3
# ABOUTME: Run byte-checked CUDA and video workloads through the NVIDIA guest driver.
# ABOUTME: Compare the 250-frame result with the native A2000 595.91.07 control.

import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import time

CLOCK_SLEW_LIMIT_NS = 20_000_000

REFERENCE = {
    "trial.hevc": "cc1a86e9884f8e45dd25b5e45db1503aedd78a55d46a2b6ff2137748d0a83449",
    "trial.framemd5": "483654b38e72f30df9a9396ade884b7905e6d236cc0bdc2491c7597238f4a1c3",
    "trial.nvdec.framemd5": "5b2c65326964ade7cc57d694879452a853d2c074be502972726c6bdcf05e18ac",
}


def run(stage, *command, cwd=None, repeat=False):
    print("Running", *command, flush=True)
    deadline = time.monotonic_ns() + (7_000_000_000 if repeat else 0)
    while True:
        started = time.monotonic_ns()
        subprocess.run(["timeout", "-k", "5", "60", *command], cwd=cwd, check=True)
        finished = time.monotonic_ns()
        print(f"Workload stage: {stage} {started} {finished}", flush=True)
        if finished >= deadline:
            break


def wait_for_stage(start, stage):
    if start:
        time.sleep(max(0, (start + stage * 15_000_000_000 - time.monotonic_ns()) / 1e9))


def clock_anchor():
    before = time.monotonic_ns()
    utc = time.time_ns()
    after = time.monotonic_ns()
    return utc - (before + after) // 2


def main(seed, start, native):
    anchor = clock_anchor()
    print(f"Guest UTC anchor (ns): {anchor}", flush=True)
    if start:
        start -= anchor
    if not native:
        for name in ("h2-matmul", "h2-big-memcpy"):
            with Path("/home/gputrial/trial", name).open("rb") as binary:
                print(f"Probe sha256={hashlib.file_digest(binary, 'sha256').hexdigest()} {name}", flush=True)
        wait_for_stage(start, 0)
        run("cuda", "./h2-matmul", seed, cwd="/home/gputrial/trial", repeat=bool(start))
        wait_for_stage(start, 1)
        run("dma", "./h2-big-memcpy", "65536", seed, cwd="/home/gputrial/trial", repeat=bool(start))
    print(subprocess.check_output(["ffmpeg", "-version"], text=True), end="", flush=True)
    ffmpeg = ("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n")
    with tempfile.TemporaryDirectory(prefix="kayfabe-h2-workload-") as output:
        wait_for_stage(start, 2)
        run("nvenc", *ffmpeg, "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=60",
            "-frames:v", "250", "-pix_fmt", "yuv420p", "-c:v", "hevc_nvenc",
            "-f", "hevc", "trial.hevc", cwd=output)
        run("cpu-decode", *ffmpeg, "-threads", "2", "-i", "trial.hevc",
            "-f", "framemd5", "trial.framemd5", cwd=output)
        wait_for_stage(start, 3)
        run("nvdec", *ffmpeg, "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
            "-i", "trial.hevc", "-vf", "hwdownload,format=nv12", "-f", "framemd5",
            "trial.nvdec.framemd5", cwd=output)
        for filename, expected in REFERENCE.items():
            digest = hashlib.sha256(Path(output, filename).read_bytes()).hexdigest()
            print(digest, filename, flush=True)
            if not native and digest != expected:
                raise RuntimeError(f"{filename} differs from the native A2000 control")
    if not native and abs(clock_anchor() - anchor) > CLOCK_SLEW_LIMIT_NS:
        raise RuntimeError("Guest UTC changed relative to its monotonic clock during the suite")
    print("Native reference hashes generated" if native else
          "PASS: workload output matches the native checks", flush=True)


if __name__ == "__main__":
    try:
        native = sys.argv[1:] == ["--native"]
        seed, start = (sys.argv[1:] or ["1", "0"]) if not native else ("0", "0")
        main(seed, int(start), native)
    except subprocess.CalledProcessError:
        log = subprocess.run(["dmesg"], capture_output=True, text=True, check=True)
        for line in log.stdout.splitlines():
            if any(term in line.lower() for term in ("nvidia", "nvrm", "uvm", "xid")):
                print(line, flush=True)
        raise
