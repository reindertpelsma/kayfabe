#!/usr/bin/env python3
# ABOUTME: Exercise two synthetic H2 devices through stock Proxmox QEMU.
# ABOUTME: Verify BAR1 mappings survive removal of the other guest's device.

import contextlib
import os
import pwd
import socket
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from exercise import MODULE, detach_vm_args, exercise, release_trial_vm, remove_device, run, unload_trial_module, wait_for

def attach(stack, vmid, user, create):
    resources = contextlib.ExitStack()
    stack.callback(release_trial_vm, vmid, resources)
    token = str(uuid.uuid4())
    device = Path("/sys/bus/mdev/devices", token)
    control = Path("/dev", f"{MODULE}-{token}")
    resources.callback(remove_device, device)
    create.write_text(token)
    wait_for(control.exists, f"control device for {vmid}")
    os.chown(control, user.pw_uid, user.pw_gid)
    qemu_arg = f"-device vfio-pci,sysfsdev={device},id=h2bar"
    resources.callback(detach_vm_args, vmid, qemu_arg)
    run("qm", "set", vmid, "--args", qemu_arg)
    run("qm", "start", vmid)
    wait_for(lambda: run("qm", "guest", "cmd", vmid, "ping", timeout=8) == "",
             f"guest agent for {vmid}", timeout=60)
    return control

def main():
    if os.getuid() != 0 or socket.gethostname().split(".")[0] != "pve01":
        raise RuntimeError("Run as root on pve01")
    for vmid in ("9908", "9909"):
        config = run("qm", "config", vmid).splitlines()
        if (
            f"name: gpu-trial-{vmid}" not in config
            or "tags: agents" not in config
            or any(line.startswith(("args:", "hostpci")) for line in config)
            or run("qm", "status", vmid).strip() != "status: stopped"
        ):
            raise RuntimeError(f"Expected stopped, unmodified GPU trial VM {vmid}")
    if Path("/sys/module", MODULE).exists():
        raise RuntimeError("An H2 prototype instance is already present")
    user = pwd.getpwnam("pve-nvgpu-trial")
    with contextlib.ExitStack() as outer:
        run("modprobe", "mdev")
        run("modprobe", "vfio_iommu_type1")
        outer.callback(unload_trial_module)
        run("insmod", f"./{MODULE}.ko")
        create, = Path("/sys/devices", MODULE, "mdev_supported_types").glob("*/create")
        first = outer.enter_context(contextlib.ExitStack())
        second = outer.enter_context(contextlib.ExitStack())
        a = attach(first, "9908", user, create)
        b = attach(second, "9909", user, create)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(exercise, vmid, user, control)
                       for vmid, control in (("9908", a), ("9909", b))]
            for result in results:
                result.result()
        print("PASS: two guests remapped independent BAR1 pages", flush=True)
        first.close()
        if a.exists() or not b.exists():
            raise RuntimeError("Removing the first device changed the wrong control endpoint")
        exercise("9909", user, b)
        print("PASS: second guest remapped BAR1 after first device was removed", flush=True)


if __name__ == "__main__":
    main()
