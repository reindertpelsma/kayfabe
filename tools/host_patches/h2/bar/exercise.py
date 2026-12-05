#!/usr/bin/env python3
# ABOUTME: Exercise H2 BAR mappings through a disposable Proxmox-managed Linux VM.
# ABOUTME: Tear down the experiment device, module, and temporary QEMU argument.
import argparse
import base64
import contextlib
from datetime import datetime
import json
from itertools import takewhile
import os
from pathlib import Path
import pwd
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid

MODULE = "kayfabe_h2_bar"
ROOT = Path(__file__).resolve().parent
PROGRESS = "/run/kayfabe-h2-progress"
CONTROLLER = """
import errno
import os
import sys

with open(sys.argv[1], "wb", buffering=0) as device:
    print(f"controller uid={os.getuid()}", flush=True)
    for line in sys.stdin:
        if len(line.strip()) != 1:
            raise ValueError("Expected a single slot command")
        try:
            device.write(line.strip().encode("ascii"))
            print("selected", line.strip(), flush=True)
        except OSError as error:
            if error.errno != errno.EINVAL or line.strip() != "3":
                raise
            print("rejected invalid slot", flush=True)
"""


def run(*args, input=None, timeout=45):
    result = subprocess.run(
        args, input=input, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode:
        raise RuntimeError(f"{args}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def guest(vmid, *args, script=None, async_=False):
    command = ["qm", "guest", "exec", vmid]
    if script is not None:
        command += ["--pass-stdin", "1"]
    if async_:
        command += ["--synchronous", "0"]
    result = json.loads(run(*command, "--", *args, input=script))
    if not async_ and result.get("exitcode") != 0:
        raise RuntimeError(f"Guest command {args}: {result}")
    return result


def wait_for(check, description, timeout=35):
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            last_error = str(error)
        time.sleep(0.3)
    raise RuntimeError(f"Timed out waiting for {description}. {last_error}")


def read_progress(vmid):
    return guest(vmid, "/usr/bin/cat", PROGRESS).get("out-data", "").splitlines()


def expect(vmid, step, page):
    marker = f"{step} {page}"
    wait_for(
        lambda: marker in read_progress(vmid),
        f"guest to observe {marker}",
        timeout=20,
    )
    print(f"guest observed {marker}", flush=True)


@contextlib.contextmanager
def controller(user, control):
    with subprocess.Popen(
        [sys.executable, "-u", "-c", CONTROLLER, str(control)],
        user=user.pw_uid,
        group=user.pw_gid,
        extra_groups=[],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            expect_reply(process, f"controller uid={user.pw_uid}")
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)


def expect_reply(process, expected):
    ready, _, _ = select.select([process.stdout], [], [], 15)
    reply = process.stdout.readline().strip() if ready else ""
    if reply != expected:
        raise RuntimeError(f"Expected controller reply {expected!r}, got {reply!r}")
    print(reply, flush=True)


def choose(process, slot, expect_rejection=False):
    process.stdin.write(f"{slot}\n")
    process.stdin.flush()
    expect_reply(
        process, "rejected invalid slot" if expect_rejection else f"selected {slot}"
    )


def exercise(vmid, user, control):
    sequence = ("scratch", "a", "b", "a", "scratch", "b", "scratch")
    result = guest(
        vmid, "/usr/bin/bash", "-c",
        f'exec /usr/bin/python3 - "$@" > {PROGRESS}',
        "h2-probe", *sequence,
        script=(ROOT / "probe.py").read_text(), async_=True,
    )
    pid = str(result["pid"])
    expect(vmid, 1, "scratch")
    with controller(user, control) as first:
        for step, slot, page in ((2, 1, "a"), (3, 2, "b"), (4, 1, "a")):
            choose(first, slot)
            expect(vmid, step, page)
        choose(first, 3, expect_rejection=True)
        first.kill()
        if first.wait(timeout=15) != -signal.SIGKILL:
            raise RuntimeError("The first controller did not exit with SIGKILL")
        print("first controller killed", flush=True)
        expect(vmid, 5, "scratch")

    with controller(user, control) as second:
        choose(second, 2)
        expect(vmid, 6, "b")
        second.stdin.close()
        if second.wait(timeout=15):
            raise RuntimeError("The second controller did not exit cleanly")
        expect(vmid, 7, "scratch")

    result = json.loads(run("qm", "guest", "exec-status", vmid, pid))
    if not result.get("exited") or result.get("exitcode") != 0:
        raise RuntimeError(f"Guest probe failed: {result}")
    if read_progress(vmid) != [f"{i} {page}" for i, page in enumerate(sequence, 1)]:
        raise RuntimeError("Guest probe recorded an unexpected transition")


def exercise_dma(vmid, user, control, rm_probe):
    probe = (ROOT / "dma_probe.py").read_text()
    result = guest(
        vmid, "/usr/bin/bash", "-c",
        f'exec /usr/bin/python3 - guest > {PROGRESS}',
        script=probe, async_=True,
    )
    wait_for(lambda: any(line.startswith("iova=") for line in read_progress(vmid)),
             "guest to publish the test buffer address")
    line, = [line for line in read_progress(vmid) if line.startswith("iova=")]
    iova = int(line.removeprefix("iova="), 0)
    if rm_probe is not None:
        subprocess.run(
            [str(rm_probe), control.name, hex(iova)],
            user=user.pw_uid, group=user.pw_gid, extra_groups=[], check=True, timeout=30,
        )
    result_host = subprocess.run(
        [sys.executable, "-u", "-c", probe, "host", str(control), hex(iova)],
        user=user.pw_uid, group=user.pw_gid, extra_groups=[], timeout=45,
    )
    if result_host.returncode:
        raise RuntimeError(f"Host DMA probe exited with status {result_host.returncode}")
    result = json.loads(run("qm", "guest", "exec-status", vmid, str(result["pid"])))
    if not result.get("exited") or result.get("exitcode") != 0:
        raise RuntimeError(f"Guest DMA probe failed: {result}")
    print("\n".join(read_progress(vmid)), flush=True)


def exercise_gpu_bar(vmid, user, control, probe_path):
    sequence = ("scratch", "a", "scratch")
    result = guest(
        vmid, "/usr/bin/bash", "-c",
        f'exec /usr/bin/python3 - "$@" > {PROGRESS}',
        "h2-probe", *sequence,
        script=(ROOT / "probe.py").read_text(), async_=True,
    )
    expect(vmid, 1, "scratch")
    with subprocess.Popen(
        [str(probe_path), control.name], user=user.pw_uid, group=user.pw_gid, extra_groups=[],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        try:
            expect_reply(process, "published NVIDIA framebuffer page")
            try:
                expect(vmid, 2, "a")
            except RuntimeError:
                pid = str(result["pid"])
                print(run("qm", "guest", "exec-status", vmid, pid), flush=True)
                print(read_progress(vmid), flush=True)
                raise
            process.stdin.write("unmap\n")
            process.stdin.flush()
            expect_reply(process, "dropped NVIDIA framebuffer mapping")
            expect(vmid, 3, "scratch")
            if process.wait(timeout=15):
                raise RuntimeError("The NVIDIA framebuffer provider did not exit cleanly")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=15)
    status = json.loads(run("qm", "guest", "exec-status", vmid, str(result["pid"])))
    if not status.get("exited") or status.get("exitcode") != 0:
        raise RuntimeError(f"Guest framebuffer probe failed: {status}")


def exercise_irq(vmid, user, control):
    source = base64.b64encode((ROOT / "irq_probe.c").read_bytes()).decode()
    setup = r'''
import base64
import pathlib
import os
import subprocess
import sys
import tempfile

with tempfile.TemporaryDirectory(prefix="h2-irq-") as name:
    path = pathlib.Path(name)
    (path / "irq_probe.c").write_bytes(base64.b64decode(sys.argv[1]))
    (path / "Makefile").write_text("obj-m := irq_probe.o\n")
    subprocess.run(
        ["make", "-C", f"/lib/modules/{os.uname().release}/build",
         f"M={name}", "modules"], check=True,
    )
    subprocess.run(["insmod", str(path / "irq_probe.ko")], check=True)
'''
    guest(vmid, "/usr/bin/python3", "-", source, script=setup)
    forward = '''
import fcntl
import os
import struct
import sys

with open(sys.argv[1], "r+b", buffering=0) as control:
    sources = [os.eventfd(0, os.EFD_CLOEXEC) for _ in range(2)]
    for vector, fd in enumerate(sources):
        fcntl.ioctl(control, 0x40084b22, struct.pack("=Ii", vector, fd))
    print("registered two interrupt sources", flush=True)
    for line in sys.stdin:
        vector = int(line)
        os.eventfd_write(sources[vector], 1)
        print(f"signalled vector {vector}", flush=True)
'''

    def counts():
        output = guest(vmid, "/usr/bin/cat", "/proc/interrupts")["out-data"]
        return {
            fields[-1]: sum(map(int, takewhile(str.isdecimal, fields[1:])))
            for line in output.splitlines()
            if (fields := line.split()) and fields[-1] in ("h2-vector-0", "h2-vector-1")
        }

    initial = {"h2-vector-0": 0, "h2-vector-1": 0}
    if counts() != initial:
        raise RuntimeError("The guest did not register both idle MSI-X vectors")
    with subprocess.Popen(
        [sys.executable, "-u", "-c", forward, str(control)],
        user=user.pw_uid, group=user.pw_gid, extra_groups=[],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as process:
        try:
            expect_reply(process, "registered two interrupt sources")
            process.stdin.write("1\n")
            process.stdin.flush()
            expect_reply(process, "signalled vector 1")
            wait_for(lambda: counts() == {**initial, "h2-vector-1": 1}, "guest MSI-X vector 1")
            process.stdin.write("0\n")
            process.stdin.flush()
            expect_reply(process, "signalled vector 0")
            wait_for(lambda: counts() == {"h2-vector-0": 1, "h2-vector-1": 1}, "guest MSI-X vector 0")
            guest(vmid, "/usr/sbin/rmmod", "irq_probe")
            if counts():
                raise RuntimeError("The guest interrupt registrations survived removal")
            process.stdin.close()
            if process.wait(timeout=10):
                raise RuntimeError("The interrupt source controller failed")
        finally:
            if process.poll() is None:
                process.kill()
    print("PASS: stock QEMU routed both controller eventfds to guest MSI-X", flush=True)


def boot_nvidia(vmid):
    probe = """
import subprocess

def fail(code):
    log = subprocess.run(["dmesg"], capture_output=True, text=True, check=True)
    for line in log.stdout.splitlines():
        if any(term in line.lower() for term in ("nvidia", "nvrm", "rm_init", "pci 0000:00:01")):
            print(line)
    raise SystemExit(code)

for command in (
    ["lspci", "-nnkvv", "-d", "10de:"],
    ["/usr/sbin/modinfo", "-F", "version", "nvidia"],
    ["timeout", "-k", "3", "20", "/usr/sbin/modprobe", "-a", "nvidia", "nvidia_uvm"],
    ["nvidia-modprobe", "-c", "255", "-c", "0"],
    ["nvidia-modprobe", "-u"],
):
    result = subprocess.run(command)
    if result.returncode:
        fail(result.returncode)
version = subprocess.check_output(["cat", "/sys/module/nvidia/version"], text=True).strip()
print(f"Loaded NVIDIA version: {version}")
if version != "595.91.07":
    fail(1)
result = subprocess.run(["timeout", "-k", "3", "18", "nvidia-smi", "-L"],
                        capture_output=True, text=True)
print(result.stdout, end="")
print(result.stderr, end="")
if result.returncode or "NVIDIA RTX A2000" not in result.stdout:
    fail(result.returncode or 1)
print("PASS: stock NVIDIA guest driver initialized the H2 A2000")
"""
    result = guest(vmid, "/usr/bin/python3", "-u", "-", script=probe)
    print(result["out-data"], end="", flush=True)
    device, = [line for line in result["out-data"].splitlines() if line.startswith("GPU ")]
    return device.partition("UUID: ")[2].removesuffix(")")


def run_workloads(vmid, start=0):
    script = (ROOT / "workload_probe.py").read_text()
    process = guest(vmid, "/usr/bin/python3", "-u", "-", vmid, str(start), script=script, async_=True)
    status = {}

    def exited():
        status.update(json.loads(run("qm", "guest", "exec-status", vmid, str(process["pid"]))))
        return status.get("exited", False)

    wait_for(exited, f"GPU workloads in VM {vmid}", timeout=330)
    if status.get("out-truncated") or status.get("err-truncated"):
        raise RuntimeError(f"GPU workload output was truncated in VM {vmid}")
    output = status.get("out-data", "")
    print(f"VM {vmid} workloads:\n{output}", end="", flush=True)
    if status.get("exitcode") != 0:
        raise RuntimeError(f"GPU workload VM {vmid} failed: {status}")
    print(status.get("err-data", ""), end="", file=sys.stderr, flush=True)
    clock_prefix = "Guest UTC anchor (ns): "
    anchors = [int(line.removeprefix(clock_prefix)) for line in output.splitlines()
               if line.startswith(clock_prefix)]
    if len(anchors) != 1:
        raise RuntimeError(f"Expected exactly one clock anchor in VM {vmid}")
    anchor = anchors[0]
    intervals = {}
    prefix = "Workload stage: "
    for line in output.splitlines():
        if line.startswith(prefix):
            stage, start, end = line.removeprefix(prefix).split()
            intervals.setdefault(stage, []).append((anchor + int(start), anchor + int(end)))
    return intervals


def stop_trial_vm(vmid):
    try:
        if run("qm", "status", vmid).strip() == "status: stopped":
            return
    except (RuntimeError, subprocess.TimeoutExpired):
        pass
    try:
        run("qm", "shutdown", vmid, "--timeout", "25", timeout=32)
    except (RuntimeError, subprocess.TimeoutExpired):
        run("qm", "stop", vmid)
    if run("qm", "status", vmid).strip() != "status: stopped":
        raise RuntimeError(f"VM {vmid} is still running; preserving its backing resources")


def unload_trial_module():
    if (Path("/sys/module") / MODULE).exists():
        run("rmmod", MODULE)


def release_trial_vm(vmid, resources):
    stop_trial_vm(vmid)
    resources.close()


def detach_vm_args(vmid, qemu_arg):
    arguments = [line for line in run("qm", "config", vmid).splitlines()
                 if line.startswith("args:")]
    if arguments:
        if arguments != [f"args: {qemu_arg}"]:
            raise RuntimeError(f"VM {vmid}'s QEMU arguments changed during the test")
        run("qm", "set", vmid, "--delete", "args")


def remove_device(device):
    if device.exists():
        (device / "remove").write_text("1")


def reap_controller(process):
    try:
        status = process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        status = process.wait(timeout=10)
    if status:
        raise RuntimeError(f"H2 controller exited {status}")


def kernel_events(since):
    command = ("journalctl", "-k", "--since", since, "--grep", MODULE, "--no-pager")
    events = subprocess.run(command, capture_output=True, text=True, check=False)
    if events.returncode not in (0, 1) or events.stderr:
        raise RuntimeError(f"{command}: {events.stderr}")
    return events.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vmid", required=True, choices=("9908", "9909"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dma", action="store_true")
    mode.add_argument("--irq", action="store_true")
    mode.add_argument("--register-probe", type=Path)
    mode.add_argument("--doorbell", action="store_true")
    mode.add_argument("--mapped-doorbell", action="store_true")
    mode.add_argument("--gpu-bar-probe", type=Path)
    parser.add_argument("--mapped-windows", action="store_true")
    parser.add_argument("--nvidia-boot", action="store_true")
    parser.add_argument("--workloads", action="store_true")
    ram = parser.add_mutually_exclusive_group()
    ram.add_argument("--shared-ram", action="store_true")
    ram.add_argument("--shared-file-ram", action="store_true")
    parser.add_argument("--dkms", action="store_true", help="Load the installed module")
    parser.add_argument("--rm-probe", type=Path)
    args = parser.parse_args()
    if args.rm_probe is not None and (not args.dma or not args.rm_probe.is_absolute()):
        parser.error("--rm-probe requires --dma and an absolute executable path")
    if args.gpu_bar_probe is not None and not args.gpu_bar_probe.is_absolute():
        parser.error("--gpu-bar-probe requires an absolute executable path")
    if args.register_probe is not None and not args.register_probe.is_absolute():
        parser.error("--register-probe requires an absolute executable path")
    if args.workloads and not args.nvidia_boot:
        parser.error("--workloads requires --nvidia-boot")
    if args.nvidia_boot and (not args.register_probe or not args.shared_file_ram):
        parser.error("--nvidia-boot requires --register-probe and --shared-file-ram")
    if args.mapped_windows and not args.register_probe:
        parser.error("--mapped-windows requires --register-probe")
    if args.shared_file_ram and not args.register_probe:
        parser.error("--shared-file-ram requires --register-probe")
    vmid = args.vmid
    if os.getuid() != 0 or socket.gethostname().split(".")[0] != "pve01":
        parser.error("Run as root on pve01")

    config = run("qm", "config", vmid).splitlines()
    if (
        f"name: gpu-trial-{vmid}" not in config
        or "tags: agents" not in config
        or any(line.startswith(("args:", "hostpci")) for line in config)
        or run("qm", "status", vmid).strip() != "status: stopped"
    ):
        parser.error(f"Expected the stopped, unmodified GPU test guest {vmid}")
    if Path("/sys/module", MODULE).exists():
        parser.error("An H2 prototype instance is already present")

    user = pwd.getpwnam("pve-nvgpu-trial")
    device_name = str(uuid.uuid4())
    control = Path("/dev", f"{MODULE}-{device_name}")
    device = Path("/sys/bus/mdev/devices", device_name)
    types = Path("/sys/devices", MODULE, "mdev_supported_types")
    qemu_arg = f"-device vfio-pci,sysfsdev={device},id=h2bar"
    if args.nvidia_boot:
        qemu_arg = "-device pcie-root-port,id=h2root,chassis=12 " + qemu_arg + ",bus=h2root"
    if args.shared_ram:
        memory, = [line.removeprefix("memory: ") for line in config if line.startswith("memory: ")]
        qemu_arg += (
            f" -object memory-backend-memfd,id=h2ram,size={int(memory)}M,share=on"
            " -machine memory-backend=h2ram"
        )
    registers = None
    ram_directory = None
    ram_args = []
    installed = False
    configured = False
    started = False
    events = ""
    since = datetime.now().isoformat(sep=" ", timespec="microseconds")
    try:
        if args.shared_file_ram:
            if "machine: q35" not in config or "memory: 4096" not in config:
                raise RuntimeError("Expected the trial Q35 guest with 4096 MiB")
            memory, = [line.removeprefix("memory: ") for line in config if line.startswith("memory: ")]
            ram_directory = tempfile.mkdtemp(prefix="kayfabe-h2-ram-", dir="/dev/shm")
            os.chmod(ram_directory, 0o711)
            backing = Path(ram_directory, "guest-ram")
            backing.touch(mode=0o600, exist_ok=False)
            os.truncate(backing, int(memory) * (1 << 20))
            os.chown(backing, user.pw_uid, user.pw_gid)
            qemu_arg += (
                f" -object memory-backend-file,id=h2ram,mem-path={backing},"
                f"size={int(memory)}M,share=on"
                " -machine memory-backend=h2ram,max-ram-below-4g=2G"
            )
            ram_args = [str(backing), str(2 << 30)]
        run("modprobe", "mdev")
        run("modprobe", "vfio_iommu_type1")
        module_args = ["mapped_doorbell=1"] if args.mapped_doorbell else []
        if args.register_probe:
            module_args.append("register_bytes=16777216")
        installed = True
        if args.dkms:
            run("modprobe", MODULE, *module_args)
        else:
            run("insmod", str(ROOT / f"{MODULE}.ko"), *module_args)
        create = list(types.glob("*/create"))
        if len(create) != 1:
            raise RuntimeError(f"Expected a single H2 mdev type, found {create}")
        create[0].write_text(device_name)
        wait_for(control.exists, "the H2 control device", timeout=10)
        os.chown(control, user.pw_uid, user.pw_gid)
        print(f"mdev {device_name}", flush=True)
        if args.register_probe:
            identity, = [line for line in config if line.startswith("smbios1: uuid=")]
            vm_uuid = identity.removeprefix("smbios1: uuid=").split(",")[0]
            serve_mode = "--serve-registers"
            if args.nvidia_boot:
                serve_mode = "--serve-nvidia"
            elif args.mapped_windows:
                serve_mode = "--serve-windows"
            registers = subprocess.Popen(
                [str(args.register_probe), serve_mode, "0", "595.91.07",
                 vm_uuid, control.name, *ram_args],
                user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                stdout=subprocess.PIPE, text=True,
            )
            expect_reply(registers, "serving 16777216 BAR0 register bytes")
        configured = True
        run("qm", "set", vmid, "--args", qemu_arg)
        started = True
        run("qm", "start", vmid)
        qemu_pid = Path(f"/run/qemu-server/{vmid}.pid").read_text().strip()
        qemu = Path(f"/proc/{qemu_pid}/exe").resolve()
        if qemu != Path("/usr/bin/kvm").resolve():
            raise RuntimeError(f"Unexpected QEMU executable {qemu}")
        print(f"VM {vmid} packaged QEMU {qemu}", flush=True)
        wait_for(lambda: run("qm", "guest", "cmd", vmid, "ping", timeout=8) == "",
                 "guest agent", timeout=60)
        if args.nvidia_boot:
            boot_nvidia(vmid)
            if args.workloads:
                run_workloads(vmid)
        elif args.register_probe:
            probe = (ROOT / "register_probe.py").read_text()
            result = guest(vmid, "/usr/bin/python3", "-", script=probe)
            print(result["out-data"], end="", flush=True)
            if args.mapped_windows:
                probe = (ROOT / "window_probe.py").read_text()
                result = guest(vmid, "/usr/bin/python3", "-", script=probe)
                print(result["out-data"], end="", flush=True)
        elif args.irq:
            exercise_irq(vmid, user, control)
        elif args.dma:
            exercise_dma(vmid, user, control, args.rm_probe)
        elif args.mapped_doorbell:
            probe = (ROOT / "doorbell_probe.py").read_text()
            with subprocess.Popen(
                [sys.executable, "-u", "-c", probe, "controller", str(control)],
                user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                stdout=subprocess.PIPE, text=True,
            ) as process:
                try:
                    expect_reply(process, f"controller uid={user.pw_uid}")
                    result = guest(vmid, "/usr/bin/python3", "-", "mapped", script=probe)
                    print(result.get("out-data", ""), end="", flush=True)
                    expect_reply(process, "verified 4096 mapped doorbell updates")
                    if process.wait(timeout=10):
                        raise RuntimeError("Doorbell controller failed")
                finally:
                    if process.poll() is None:
                        process.kill()
        elif args.doorbell:
            result = guest(vmid, "/usr/bin/python3", "-",
                           script=(ROOT / "doorbell_probe.py").read_text())
            print(result.get("out-data", ""), end="", flush=True)
        elif args.gpu_bar_probe:
            exercise_gpu_bar(vmid, user, control, args.gpu_bar_probe)
        else:
            exercise(vmid, user, control)
    finally:
        try:
            if started:
                stop_trial_vm(vmid)
            # Keep independent cleanup steps running when another step fails.
            with contextlib.ExitStack() as cleanup:
                if ram_directory is not None:
                    cleanup.callback(shutil.rmtree, ram_directory)
                if installed:
                    cleanup.callback(unload_trial_module)
                cleanup.callback(remove_device, device)
                if configured:
                    cleanup.callback(detach_vm_args, vmid, qemu_arg)
                if registers is not None:
                    cleanup.callback(reap_controller, registers)
        finally:
            if installed:
                try:
                    events = kernel_events(since)
                except RuntimeError as error:
                    print(error, file=sys.stderr, flush=True)
                else:
                    print(events, end="", flush=True)

    if args.register_probe:
        return
    if args.irq:
        return
    if args.dma:
        if "released the VFIO DMA page" not in events:
            raise RuntimeError("The VFIO DMA pin was not released")
        print("PASS: GPU DMA round trip through unmodified Proxmox QEMU", flush=True)
        return
    if args.mapped_doorbell:
        if ("doorbells=0 ioeventfd_requests=0" not in events or
                not re.search(r"doorbell_reads=0 doorbell_faults=[1-9]\d*", events)):
            raise RuntimeError("Mapped doorbells used the VFIO I/O path")
        print("PASS: mapped doorbell updates reached the unprivileged controller", flush=True)
        return
    if args.doorbell:
        if "doorbells=4096 ioeventfd_requests=0" not in events:
            raise RuntimeError("The stock QEMU doorbell path differed from the expected VFIO writes")
        print("PASS: all doorbells reached stock VFIO without an ioeventfd request", flush=True)
        return
    if args.gpu_bar_probe:
        if "revoked source GPU mapping" not in events:
            raise RuntimeError("No NVIDIA source mapping invalidation was observed")
        print("PASS: stock QEMU mapped a real NVIDIA page and recovered on revocation", flush=True)
        return
    counters = re.findall(r"slot=\d+ faults=(\d+) bar_reads=(\d+)", events)
    if not counters or int(counters[-1][0]) < 7 or int(counters[-1][1]) != 0:
        raise RuntimeError("Expected at least seven faults and zero VFIO BAR reads")
    print("PASS: stock QEMU remapped a live guest BAR and recovered from controller exit",
          flush=True)


if __name__ == "__main__":
    main()
