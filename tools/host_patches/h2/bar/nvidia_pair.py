#!/usr/bin/env python3
# ABOUTME: Drive two NVIDIA-backed H2 guests concurrently on stock Proxmox QEMU.
# ABOUTME: Restart one guest while the other keeps submitting checked CUDA work.

import base64
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid

from exercise import (
    MODULE, ROOT, boot_nvidia, detach_vm_args, expect_reply, guest, reap_controller, release_trial_vm,
    remove_device, run, run_workloads, unload_trial_module, wait_for,
)

GPU_VMS = ("9908", "9909")
LOW_RAM = 2 << 30
SURVIVOR_LOG = "/run/kayfabe-h2-survivor"


def config_for(vmid):
    config = run("qm", "config", vmid).splitlines()
    if (
        f"name: gpu-trial-{vmid}" not in config or "tags: agents" not in config
        or "machine: q35" not in config or "memory: 4096" not in config
        or any(line.startswith(("args:", "hostpci")) for line in config)
        or run("qm", "status", vmid).strip() != "status: stopped"
    ):
        raise RuntimeError(f"Expected the stopped and unmodified Q35 trial VM {vmid}")
    identity, = [line for line in config if line.startswith("smbios1: uuid=")]
    return identity.removeprefix("smbios1: uuid=").split(",")[0]


def drain_controller_output(process):
    for line in process.stdout:
        print(line, end="", flush=True)


def watch_controller(stack, vmid, process):
    stopping = threading.Event()
    failures = []

    def monitor():
        while not stopping.wait(0.1):
            status = process.poll()
            if status is not None:
                failures.append(f"VM {vmid} controller exited with status {status}")
                try:
                    run("qm", "stop", vmid)
                except (RuntimeError, subprocess.TimeoutExpired) as error:
                    failures.append(str(error))
                return

    def finish():
        stopping.set()
        thread.join()
        if failures:
            raise RuntimeError("\n".join(failures))

    thread = threading.Thread(target=monitor, name=f"h2-watch-{vmid}")
    thread.start()
    stack.callback(finish)


def launch(stack, vmid, controller, user, create, *, isolation=False, gpu_name="NVIDIA RTX A2000"):
    vm_uuid = config_for(vmid)
    resources = contextlib.ExitStack()
    stack.callback(release_trial_vm, vmid, resources)
    token = str(uuid.uuid4())
    device = Path("/sys/bus/mdev/devices", token)
    control = Path("/dev", f"{MODULE}-{token}")
    resources.callback(remove_device, device)
    create.write_text(token)
    wait_for(control.exists, f"control device for {vmid}")
    os.chown(control, user.pw_uid, user.pw_gid)
    directory = tempfile.mkdtemp(prefix="h2-pair-ram-", dir="/dev/shm")
    resources.callback(shutil.rmtree, directory)
    os.chmod(directory, 0o711)
    backing = Path(directory, "guest-ram")
    backing.touch(mode=0o600, exist_ok=False)
    os.truncate(backing, 4 << 30)
    os.chown(backing, user.pw_uid, user.pw_gid)
    mode = "--serve-windows" if isolation else "--serve-nvidia"
    process = subprocess.Popen(
        [str(controller), mode, "0", "595.91.07", vm_uuid, control.name,
         str(backing), str(LOW_RAM)],
        user=user.pw_uid, group=user.pw_gid, extra_groups=[], stdout=subprocess.PIPE, text=True,
    )
    resources.callback(reap_controller, process)
    expect_reply(process, "serving 16777216 BAR0 register bytes")
    threading.Thread(target=drain_controller_output, args=(process,), daemon=True).start()
    qemu_arg = (
        "-device pcie-root-port,id=h2root,chassis=12 "
        f"-device vfio-pci,sysfsdev={device},id=h2bar,bus=h2root "
        f"-object memory-backend-file,id=h2ram,mem-path={backing},size=4096M,share=on "
        "-machine memory-backend=h2ram,max-ram-below-4g=2G"
    )
    resources.callback(detach_vm_args, vmid, qemu_arg)
    run("qm", "set", vmid, "--args", qemu_arg)
    run("qm", "start", vmid)
    watch_controller(stack, vmid, process)
    qemu_pid = Path(f"/run/qemu-server/{vmid}.pid").read_text().strip()
    qemu = Path(f"/proc/{qemu_pid}/exe").resolve()
    if qemu != Path("/usr/bin/kvm").resolve():
        raise RuntimeError(f"Unexpected QEMU executable {qemu}")
    print(f"VM {vmid} packaged QEMU {qemu} (pid {qemu_pid})", flush=True)
    wait_for(lambda: run("qm", "guest", "cmd", vmid, "ping", timeout=8) == "",
             f"guest agent for {vmid}", timeout=60)
    if not isolation:
        return boot_nvidia(vmid, gpu_name)


def check_isolation(second):
    script = (ROOT / "window_probe.py").read_text()
    markers = ("0xa2000990", "0xa2001990")

    def check(vmid, action, marker):
        result = guest(vmid, "/usr/bin/python3", "-", action, marker, script=script)
        print(f"VM {vmid} {result['out-data']}", end="", flush=True)

    for action in ("write", "read"):
        for vmid, marker in zip(GPU_VMS, markers, strict=True):
            check(vmid, action, marker)
    second.close()
    check(GPU_VMS[0], "read", markers[0])
    print("PASS: independent guest PRAMIN and aperture markers survived peer writes and teardown", flush=True)


def survivor_log(vmid):
    result = guest(vmid, "/usr/bin/cat", SURVIVOR_LOG)
    return result.get("out-data", "").splitlines()


def check_restart(first_vmid, second_vmid, restart):
    script = """
import subprocess
import time

end = time.monotonic() + 75
while time.monotonic() < end:
    for binary, args in (("h2-matmul", ["1"]), ("h2-big-memcpy", ["65536", "1"])):
        subprocess.run(["timeout", "-k", "5", "30", "/home/gputrial/trial/" + binary, *args], check=True)
    print("iteration passed", flush=True)
"""
    proc = guest(first_vmid, "/usr/bin/bash", "-c",
                 f"exec /usr/bin/python3 -u - > {SURVIVOR_LOG}", script=script, async_=True)
    wait_for(lambda: "iteration passed" in survivor_log(first_vmid),
             "the survivor's first CUDA iteration", timeout=50)
    before = survivor_log(first_vmid).count("iteration passed")
    start = time.monotonic()
    restart()
    after = survivor_log(first_vmid).count("iteration passed")
    if after <= before:
        raise RuntimeError("The survivor completed no CUDA iterations during the peer restart")
    print(f"PASS: survivor completed {after - before} checked CUDA iterations "
          f"over {time.monotonic() - start:.1f}s of peer restart", flush=True)
    run_workloads(second_vmid)
    status = {}

    def exited():
        status.update(json.loads(run("qm", "guest", "exec-status", first_vmid, str(proc["pid"]))))
        return status.get("exited", False)

    wait_for(exited, "the survivor's CUDA loop", timeout=110)
    if status.get("exitcode") != 0:
        raise RuntimeError(f"The survivor failed: {status}\n" + "\n".join(survivor_log(first_vmid)))
    print(f"PASS: survivor completed {survivor_log(first_vmid).count('iteration passed')} checked CUDA iterations in total",
          flush=True)


def clock_offset(vmid):
    path = f"/run/qemu-server/{vmid}.qga"
    with socket.socket(socket.AF_UNIX) as agent:
        agent.settimeout(4)
        agent.connect(path)
        with agent.makefile("rb") as replies:
            # Establish the stream before measuring to exclude reconnect and CLI overhead.
            token = time.monotonic_ns()
            sync = {"execute": "guest-sync-delimited", "arguments": {"id": token}}
            agent.sendall(b"\xff" + json.dumps(sync).encode() + b"\n")
            while True:
                reply = replies.readline()
                if not reply:
                    raise RuntimeError(f"VM {vmid} guest agent disconnected during clock calibration")
                if b"\xff" in reply and json.loads(reply.rsplit(b"\xff", 1)[1]).get("return") == token:
                    break
            def request(command, arguments):
                message = {"execute": command, "arguments": arguments}
                agent.sendall(json.dumps(message).encode() + b"\n")
                response = json.loads(replies.readline())
                if "return" not in response:
                    raise RuntimeError(f"VM {vmid} clock calibration {command}: {response}")
                return response["return"]

            samples = []
            for _ in range(3):
                before = time.monotonic_ns()
                process = request("guest-exec", {
                    "path": "/usr/bin/python3",
                    "arg": ["-c", "import time; print(time.monotonic_ns())"],
                    "capture-output": True,
                })
                while True:
                    result = request("guest-exec-status", {"pid": process["pid"]})
                    after = time.monotonic_ns()
                    if result["exited"]:
                        break
                    if after - before >= 4_000_000_000:
                        raise RuntimeError(f"VM {vmid} did not return a clock sample")
                    time.sleep(0.005)
                if result.get("exitcode") != 0 or result.get("out-truncated"):
                    raise RuntimeError(f"VM {vmid} clock sample failed: {result}")
                ticks = int(base64.b64decode(result["out-data"], validate=True))
                samples.append((before - ticks, after - ticks))
    return min(samples, key=lambda sample: sample[1] - sample[0])


def check_concurrent():
    calibration = {vmid: clock_offset(vmid) for vmid in GPU_VMS}
    start = time.monotonic_ns() + 5_000_000_000
    with ThreadPoolExecutor(max_workers=len(GPU_VMS)) as pool:
        results = [
            pool.submit(run_workloads, vmid, start - sum(calibration[vmid]) // 2)
            for vmid in GPU_VMS
        ]
        stages = [result.result() for result in results]
    for vmid in GPU_VMS:
        before = calibration[vmid]
        after = clock_offset(vmid)
        calibration[vmid] = (
            min(before[0], after[0]),
            max(before[1], after[1]),
        )
        print(f"VM {vmid} guest-to-host monotonic offset bounds (ns): {calibration[vmid]}", flush=True)
    for stage in ("cuda", "dma", "nvenc", "nvdec"):
        first, second = (points[stage] for points in stages)
        first_low, first_high = calibration[GPU_VMS[0]]
        second_low, second_high = calibration[GPU_VMS[1]]
        overlap = max(
            min(first_end + first_low, second_end + second_low)
            - max(first_start + first_high, second_start + second_high)
            for first_start, first_end in first
            for second_start, second_end in second
        )
        if overlap <= 0:
            raise RuntimeError(f"No measured {stage} command overlap within clock bounds")
        print(f"PASS: {stage} command intervals overlapped by at least {overlap / 1e9:.3f}s", flush=True)


def receipt(label, path):
    with path.open("rb") as stream:
        print(f"{label} sha256={hashlib.file_digest(stream, 'sha256').hexdigest()} path={path}", flush=True)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controller", type=Path)
    parser.add_argument("--dkms", action="store_true")
    parser.add_argument("--revision", required=True, help="Git revision of the staged controller and module sources")
    parser.add_argument("--gpu-name", default="NVIDIA RTX A2000")
    parser.add_argument("--isolation", action="store_true", help="check the live windows with a synthetic PCI ID")
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0] != "pve01":
        parser.error("Run as root on pve01")
    if not re.fullmatch(r"[0-9a-f]{40}", args.revision):
        parser.error("Give the full Git commit ID for the staged source")
    if not args.controller.is_absolute():
        parser.error("Give the absolute controller executable path")
    if Path("/sys/module", MODULE).exists():
        parser.error("An H2 prototype instance is already present")
    for vmid in GPU_VMS:
        config_for(vmid)
    disk = os.statvfs("/dev/shm")
    if disk.f_bavail * disk.f_frsize < 8 << 30:
        parser.error("The two test guests require 8 GiB free in /dev/shm")
    driver = Path("/sys/module/nvidia/version").read_text().strip()
    if driver != "595.91.07":
        parser.error(f"Expected loaded NVIDIA driver 595.91.07, got {driver}")
    print(f"Staged Kayfabe source revision (operator receipt): {args.revision}; kernel: {os.uname().release}; NVIDIA: {driver}", flush=True)
    print(run("dpkg-query", "-W", "pve-qemu-kvm").strip(), flush=True)
    receipt("controller", args.controller)
    receipt("QEMU", Path("/usr/bin/kvm").resolve())
    for script in (Path(__file__).resolve(), ROOT / "exercise.py", ROOT / "workload_probe.py", ROOT / "window_probe.py"):
        receipt("runner", script)
    user = pwd.getpwnam("pve-nvgpu-trial")
    module = Path(__file__).resolve().parent / f"{MODULE}.ko"
    with contextlib.ExitStack() as stack:
        run("modprobe", "mdev")
        run("modprobe", "vfio_iommu_type1")
        stack.callback(unload_trial_module)
        run(*(["modprobe", MODULE] if args.dkms else ["insmod", str(module)]), "register_bytes=16777216")
        if args.dkms:
            module = Path(run("modinfo", "-n", MODULE).strip())
            receipt("DKMS source", Path("/usr/src/kayfabe-h2-bar-0.1.0/kayfabe_h2_bar.c"))
        receipt("DKMS module" if args.dkms else "module", module)
        create, = Path("/sys/devices", MODULE, "mdev_supported_types").glob("*/create")
        first = stack.enter_context(contextlib.ExitStack())
        second = stack.enter_context(contextlib.ExitStack())
        first_uuid = launch(first, GPU_VMS[0], args.controller, user, create,
                            isolation=args.isolation, gpu_name=args.gpu_name)
        second_uuid = launch(second, GPU_VMS[1], args.controller, user, create,
                             isolation=args.isolation, gpu_name=args.gpu_name)
        if args.isolation:
            check_isolation(second)
            return
        if not first_uuid or not second_uuid or first_uuid == second_uuid:
            raise RuntimeError("Expected independent NVIDIA GPU UUIDs for the two guests")
        check_concurrent()

        def restart():
            second.close()
            if launch(second, GPU_VMS[1], args.controller, user, create, gpu_name=args.gpu_name) != second_uuid:
                raise RuntimeError("The restarted guest GPU UUID changed")

        check_restart(*GPU_VMS, restart)


if __name__ == "__main__":
    main()
