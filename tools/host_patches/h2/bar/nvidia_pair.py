#!/usr/bin/env python3
# ABOUTME: Drive two A2000-backed H2 guests concurrently on stock Proxmox QEMU.
# ABOUTME: Restart one guest while the other keeps submitting checked CUDA work.

from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import os
from pathlib import Path
import pwd
import socket
import subprocess
import tempfile
import time
import uuid

from exercise import MODULE, ROOT, boot_nvidia, expect_reply, guest, run, run_workloads, wait_for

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


def stop_vm(vmid):
    if run("qm", "status", vmid).strip() == "status: stopped":
        return
    try:
        run("qm", "shutdown", vmid, "--timeout", "25", timeout=32)
    except (RuntimeError, subprocess.TimeoutExpired):
        run("qm", "stop", vmid)


def stop_controller(process):
    try:
        status = process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        status = process.wait(timeout=10)
    if status:
        raise RuntimeError(f"H2 controller exited {status}")


def detach(vmid, qemu_arg):
    if f"args: {qemu_arg}" not in run("qm", "config", vmid).splitlines():
        raise RuntimeError(f"VM {vmid}'s QEMU arguments changed during the test")
    run("qm", "set", vmid, "--delete", "args")


def launch(stack, vmid, controller, user, create, *, isolation=False):
    vm_uuid = config_for(vmid)
    token = str(uuid.uuid4())
    device = Path("/sys/bus/mdev/devices", token)
    control = Path("/dev", f"{MODULE}-{token}")
    create.write_text(token)
    stack.callback((device / "remove").write_text, "1")
    wait_for(control.exists, f"control device for {vmid}")
    os.chown(control, user.pw_uid, user.pw_gid)
    directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="h2-pair-ram-", dir="/dev/shm"))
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
    stack.callback(stop_controller, process)
    expect_reply(process, "serving 16777216 BAR0 register bytes")
    qemu_arg = (
        "-device pcie-root-port,id=h2root,chassis=12 "
        f"-device vfio-pci,sysfsdev={device},id=h2bar,bus=h2root "
        f"-object memory-backend-file,id=h2ram,mem-path={backing},size=4096M,share=on "
        "-machine memory-backend=h2ram,max-ram-below-4g=2G"
    )
    run("qm", "set", vmid, "--args", qemu_arg)
    stack.callback(detach, vmid, qemu_arg)
    stack.callback(stop_vm, vmid)
    run("qm", "start", vmid)
    qemu_pid = Path(f"/run/qemu-server/{vmid}.pid").read_text().strip()
    qemu = Path(f"/proc/{qemu_pid}/exe").resolve()
    if qemu != Path("/usr/bin/kvm").resolve():
        raise RuntimeError(f"Unexpected QEMU executable {qemu}")
    print(f"VM {vmid} packaged QEMU {qemu} (pid {qemu_pid})", flush=True)
    wait_for(lambda: run("qm", "guest", "cmd", vmid, "ping", timeout=8) == "",
             f"guest agent for {vmid}", timeout=60)
    if not isolation:
        return boot_nvidia(vmid)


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
    return result["out-data"].splitlines()


def check_restart(first_vmid, second_vmid, restart):
    script = """
import subprocess
import time

end = time.monotonic() + 75
while time.monotonic() < end:
    for binary in ("matmul", "big_memcpy"):
        subprocess.run(["timeout", "-k", "5", "30", "/home/gputrial/trial/" + binary] + (["65536"] if binary == "big_memcpy" else []), check=True)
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


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("controller", type=Path)
    parser.add_argument("--dkms", action="store_true")
    parser.add_argument("--isolation", action="store_true", help="check the live windows with a synthetic PCI ID")
    args = parser.parse_args()
    if os.getuid() != 0 or socket.gethostname().split(".")[0] != "pve01":
        parser.error("Run as root on pve01")
    if not args.controller.is_absolute():
        parser.error("Give the absolute controller executable path")
    if Path("/sys/module", MODULE).exists():
        parser.error("An H2 prototype instance is already present")
    for vmid in GPU_VMS:
        config_for(vmid)
    user = pwd.getpwnam("pve-nvgpu-trial")
    module = Path(__file__).resolve().parent / f"{MODULE}.ko"
    with contextlib.ExitStack() as stack:
        run("modprobe", "mdev")
        run("modprobe", "vfio_iommu_type1")
        run(*(["modprobe", MODULE] if args.dkms else ["insmod", str(module)]), "register_bytes=16777216")
        stack.callback(run, "rmmod", MODULE)
        create, = Path("/sys/devices", MODULE, "mdev_supported_types").glob("*/create")
        first = stack.enter_context(contextlib.ExitStack())
        second = stack.enter_context(contextlib.ExitStack())
        first_uuid = launch(first, GPU_VMS[0], args.controller, user, create, isolation=args.isolation)
        second_uuid = launch(second, GPU_VMS[1], args.controller, user, create, isolation=args.isolation)
        if args.isolation:
            check_isolation(second)
            return
        if not first_uuid or not second_uuid or first_uuid == second_uuid:
            raise RuntimeError("Expected independent NVIDIA GPU UUIDs for the two guests")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(run_workloads, vmid) for vmid in GPU_VMS]
            (first_start, first_end), (second_start, second_end) = [result.result() for result in results]
        overlap = min(first_end, second_end) - max(first_start, second_start)
        if overlap <= 0:
            raise RuntimeError("The two guest workload intervals did not overlap")
        print(f"PASS: two H2 guests completed A2000 workloads with {overlap / 1e9:.2f}s overlap", flush=True)

        def restart():
            second.close()
            if launch(second, GPU_VMS[1], args.controller, user, create) != second_uuid:
                raise RuntimeError("The restarted guest GPU UUID changed")

        check_restart(*GPU_VMS, restart)


if __name__ == "__main__":
    main()
