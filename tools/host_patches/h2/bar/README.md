# H2 mediated-device BAR experiment

**STATUS: RESEARCH, results recorded below, 2026-12-05.**

This experiment tests one part of the [H2 design](../../../../docs/design/V3_VFIO_USER_FRONTEND.md).
An unmodified QEMU process maps one PCI memory region on a Linux VFIO mediated
device. A separate unprivileged process selects the backing page. The guest
continues to read through the same mapping while the controller changes pages,
exits, and restarts.

The module allocates three pages and exposes a read-only 4 KiB BAR1 on x86.
Two pages carry fixed test bytes. The third is the zero-filled scratch page.
The controller can select either test page by writing one byte to
`/dev/kayfabe_h2_bar-<mdev-uuid>`. Its file descriptor closes on exit, which selects the
scratch page. The kernel owns all three pages for the device's lifetime.

The VFIO device inode gives the module an address space scoped to this single
device. A switch publishes the selected page, waits for faults that could
still insert the previous page, and invalidates the BAR mapping. KVM follows
that invalidation through its MMU notifier. The fault handler uses the current
page and has no dependency on the controller process. The BAR read counter
records use of the VFIO read path.

## Build and run

Build with the headers of the target kernel. This experiment uses the Linux
7.0 mdev and VFIO interfaces.

```sh
make -C /lib/modules/$(uname -r)/build M="$PWD" W=1 modules
```

`exercise.py --vmid 9908` is the test runner for the existing pve01 lab.
It requires root, the stopped and tagged test VM, a Debian guest with Python
and the QEMU guest agent, and the existing unprivileged trial account. It
loads the module temporarily and starts the VM with the packaged QEMU
`vfio-pci.sysfsdev` argument. It stops the VM, removes that argument, and
unloads the module on exit. The runner verifies that the guest observed
`scratch, a, b, a, scratch, b, scratch` in one mapping. It also checks that an
invalid page selector fails and that the kernel reported no VFIO BAR reads.

## Verify interrupt delivery

Run `python3 exercise.py --vmid 9908 --irq` with guest kernel headers and
a compiler installed. The runner builds a guest test module that allocates
two MSI-X vectors. The unprivileged controller binds one eventfd per
vector and signals them separately. The runner checks both guest counters
and confirms that the guest can free the vectors.

## Verify two mediated devices

Run `python3 pair_probe.py` as root on pve01 with stopped trial VMs 9908
and 9909. Each mediated device gets a UUID-specific control endpoint.
The runner starts both guests, exercises their BAR1 mappings concurrently,
removes the first device, and repeats the sequence on the surviving guest.
The test uses kernel-owned pages and verifies independent mapping state
and teardown. Each run stops both guests and unloads the module.

## Derive the NVIDIA device layout

Build `cargo build -p kf-qemu --bin kf-h2` and run
`kf-h2 --describe 0 595.91.07 <vm-uuid>` as the trial user on the GPU host.
The controller starts Kayfabe's existing device core, reserves the 1536 MiB
trial framebuffer and prints the PCI identity and BAR regions it derives
from the host. The command exits after reporting the layout. On the A2000
it reported PCI ID `10de:2531` and BAR apertures of 16, 128 and 32 MiB.
The mediated device still exposes the synthetic probe layout.
Run `kf-h2 --bind-irqs 0 595.91.07 <vm-uuid> <control-device-name>` to bind
the device core's MSI-X eventfds to that mediated device until standard
input closes.

## Verify trapped BAR0 registers

Run `python3 exercise.py --vmid 9908 --register-probe /path/to/kf-h2`
with the freshly built controller and module. The controller publishes
Kayfabe's register shadow before the VM starts. VFIO serves reads from
that shadow and queues writes for Kayfabe to handle. The probe reads the
A2000 boot word `0x176000a1` and verifies that Kayfabe publishes each of
256 writes back to the guest. The test uses the synthetic PCI identity.

The in-process QEMU frontend uses ROM-device regions to serve BAR0 reads
from mapped memory and dispatch writes to Kayfabe. Stock QEMU VFIO uses
RAM-device regions for VFIO mmaps. The read-only BAR0 experiment below
registered a writable KVM slot over a read-only host mapping and failed.
For initial H2 integration both BAR0 directions trap. The register probe
does not wait for userspace before completing each VFIO access. In the
test, 252 of 256 immediate reads returned the prior register word.
Each polling read eventually returned the correct word. The probe also
checks the Ampere BCR_CTRL register, where the write itself determines
the valid bit. The controller supplies the hardware model's bit masks.
The module keeps the newest modeled value for that register until the
controller stops. This prevents an older update from the register
drainer from replacing it. The old module failed the immediate readback
test. The current module passed 256 immediate BCR_CTRL readbacks. Actual device completions still
come from Kayfabe. The timer, PRAMIN, and BAR1/BAR2 aperture wiring
remain outside this register test.

Add `--shared-file-ram` on the 4096 MiB Q35 trial VM to register its RAM
with the same controller. The runner uses a private tmpfs file for the
QEMU memory backend. Kayfabe maps the first 2 GiB at guest address zero
and the next 2 GiB at guest address 4 GiB. The controller unregisters
both ranges during teardown. A separate live test resolved a guest page
above 4 GiB to the matching file offset and verified a 4096-byte A2000
CUDA round trip through it.

## Install on a Proxmox test host

With DKMS and the running kernel's headers installed, run these commands as
root from this directory.

```sh
install -d /usr/src/kayfabe-h2-bar-0.1.0
install -m 0644 Makefile dkms.conf kayfabe_h2_bar.c /usr/src/kayfabe-h2-bar-0.1.0/
dkms install kayfabe-h2-bar/0.1.0 -k "$(uname -r)"
modinfo -n kayfabe_h2_bar
python3 exercise.py --vmid 9908 --dkms
```

The runner loads the installed module with `modprobe`, creates an mdev
under `/sys/devices/kayfabe_h2_bar/mdev_supported_types`, and attaches it
with `qm set 9908 --args "-device vfio-pci,sysfsdev=/sys/bus/mdev/devices/<uuid>,id=h2bar"`.
The virtual parent has no physical PCI address for Proxmox's `hostpci`
discovery. Use a stopped test VM with no existing custom QEMU arguments.
The runner removes its VM argument and mdev and unloads the module after
each test. The DMA test uses `--dma --shared-ram` for the memfd backend.

After unloading, remove the DKMS registration and installed module with
`dkms remove kayfabe-h2-bar/0.1.0 --all`. Remove the staged source directory
`/usr/src/kayfabe-h2-bar-0.1.0` if you no longer need it. Secure Boot
requires a signature that the host trusts.

## Results on pve01, 2026-12-05

All runs used the packaged Proxmox QEMU and kernel 7.0.14-31-pve. Test VM 9908
used a memfd shared memory backend. Each result answers one `To prove first`
question in `docs/design/V3_VFIO_USER_FRONTEND.md` §2 option 0.

1. **BAR replacement (design question 2): PASS.** The guest kept one mapping
   while the controller switched the backing page (`scratch, a, b, a,
   scratch, b, scratch`), including on controller exit. The module reported no
   VFIO BAR reads, so no guest access used the slow path.
2. **Trapped doorbell (question 3): PASS.** Stock QEMU sent no
   `VFIO_DEVICE_IOEVENTFD` request for the mdev BAR. All 4096 guest writes took
   the VFIO write path through QEMU. The earlier read-only BAR0 variant
   failed before the probe recorded any doorbell accesses. A trace showed
   QEMU registered the read-only host mapping with KVM slot flags `0x0`
   and reported `kvm run failed Bad address`.
3. **VFIO DMA import (question 1): PASS for file-backed guest pages.** The
   module pinned one guest page by IOVA with `vfio_pin_pages`. The
   unprivileged controller mapped it, an unprivileged CUDA client registered
   it, and the GPU wrote 4096 bytes that the guest verified. The anonymous guest RAM
   test returned EOPNOTSUPP. This probe authorizes DMA import through the
   VFIO mapping and access to the controller device. The backing type
   check alone does not establish page ownership.
4. **NVIDIA device page aliasing: PASS.** The controller mapped one page of
   its own RM device-local allocation write-combined, filled it with a
   pattern, and published the PFN into the same guest BAR1 mapping through
   `H2_MAP_GPU_PAGE`. The module accepted only a device PFN that the
   controller itself mapped (question 4 guard). The guest read the pattern
   from the whole page through the unmodified QEMU mapping, and returned to
   the scratch page after the controller dropped the source mapping.

5. **Writable mapped doorbell: PASS.** Run `exercise.py --vmid 9908
   --mapped-doorbell` with the built module. The guest writes a sequence to
   BAR0. The controller maps the same page at file offset one page, polls
   the sequence and writes an acknowledgment in a separate word. The guest
   waits for each acknowledgment before its next write. Both sides verified
   all 4096 updates with two mapping faults and zero VFIO reads, writes or
   ioeventfd requests. This tests a single acknowledged update in flight.
   It leaves back-to-back NVIDIA doorbell writes and production latency
   unmeasured.

The DKMS build on the same kernel reproduced the BAR transitions, DMA
round trip, anonymous RAM refusal, NVIDIA page alias and revocation, and
trapped doorbells. DKMS signed the module with the host's existing key
and `modprobe` loaded it. NVIDIA device emulation, interrupts raised by a
Kayfabe workload, concurrent guest GPU work, and booting with Secure Boot
enforcement remain untested.
