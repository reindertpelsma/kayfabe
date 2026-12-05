#!/usr/bin/env python3
# ABOUTME: Run byte-checked CUDA and video workloads through the NVIDIA guest driver.
# ABOUTME: Compare the 250-frame result with the native A2000 595.91.07 control.

import hashlib
from pathlib import Path
import subprocess
import tempfile
import time

REFERENCE = {
    "trial.hevc": "cc1a86e9884f8e45dd25b5e45db1503aedd78a55d46a2b6ff2137748d0a83449",
    "trial.framemd5": "483654b38e72f30df9a9396ade884b7905e6d236cc0bdc2491c7597238f4a1c3",
    "trial.nvdec.framemd5": "5b2c65326964ade7cc57d694879452a853d2c074be502972726c6bdcf05e18ac",
}


def run(*command, cwd=None):
    print("Running", *command, flush=True)
    subprocess.run(["timeout", "-k", "5", "60", *command], cwd=cwd, check=True)


def main():
    started = time.time_ns()
    run("./matmul", cwd="/home/gputrial/trial")
    run("./big_memcpy", "65536", cwd="/home/gputrial/trial")
    ffmpeg = ("ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n")
    with tempfile.TemporaryDirectory(prefix="kayfabe-h2-workload-") as output:
        run(*ffmpeg, "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=60",
            "-frames:v", "250", "-pix_fmt", "yuv420p", "-c:v", "hevc_nvenc",
            "-f", "hevc", "trial.hevc", cwd=output)
        run(*ffmpeg, "-threads", "2", "-i", "trial.hevc",
            "-f", "framemd5", "trial.framemd5", cwd=output)
        run(*ffmpeg, "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
            "-i", "trial.hevc", "-vf", "hwdownload,format=nv12", "-f", "framemd5",
            "trial.nvdec.framemd5", cwd=output)
        for filename, expected in REFERENCE.items():
            digest = hashlib.sha256(Path(output, filename).read_bytes()).hexdigest()
            print(digest, filename, flush=True)
            if digest != expected:
                raise RuntimeError(f"{filename} differs from the native A2000 control")
    print("PASS: A2000 CUDA, exact DMA, NVENC and NVDEC match the native checks", flush=True)
    print(f"Workload interval (UTC ns): {started} {time.time_ns()}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError:
        log = subprocess.run(["dmesg"], capture_output=True, text=True, check=True)
        for line in log.stdout.splitlines():
            if any(term in line.lower() for term in ("nvidia", "nvrm", "uvm", "xid")):
                print(line, flush=True)
        raise
