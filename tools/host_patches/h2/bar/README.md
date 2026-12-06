# H2 mediated-device BAR experiment

**STATUS: RESEARCH, results recorded below, 2026-12-05.**

This prototype implements the Linux mediated-device option in the
[H2 design](../../../../docs/design/V3_VFIO_USER_FRONTEND.md). Stock Proxmox
QEMU attaches the mediated device through VFIO. An unprivileged Kayfabe
controller supplies the registers, mapped apertures, and MSI-X eventfds.
Two Linux guests can share one RTX A2000 or RTX 3080 on the tested Proxmox stack.

The original page-switch test runs separately from the NVIDIA mode. The guest
continues to read through one mapping while the controller changes pages,
exits, and restarts.

The page-switch test uses three pages and exposes a read-only 4 KiB BAR1 on x86.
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
The register test uses the synthetic PCI identity.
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
initial ordering run, 252 of 256 immediate reads returned the prior register
word. A later mapped-window run measured 66 of 256.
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

## Verify native windows and the stock NVIDIA driver

Add `--mapped-windows` to the register probe to bind the full aperture
geometry while retaining the synthetic PCI identity. The guest checks
the first and last pages of each aperture. It then changes the PRAMIN
base twice and verifies the two independent values through one mapping.
It also reads the live A2000 timer through both of its BAR0 aliases.
The module resolves faults against the controller's existing maps and
revokes guest aliases when those maps change.

Run `exercise.py --vmid 9909 --register-probe /path/to/kf-h2
--shared-file-ram --nvidia-boot --workloads` for the NVIDIA PCI identity.
The runner requires `nvidia-smi -L` to identify the A2000 before it runs
the CUDA, DMA, and native-reference video checks. The PCIe root port
and PCIe capability offset make the link capability visible through
the NVIDIA PCI configuration mirror in QEMU.

H2 traps BAR0 register reads and writes. PRAMIN remains a sparse mapping
inside BAR0. The two full apertures remain mapped. The VFIO write handler
waits for Kayfabe to apply PRAMIN base writes and arm MMU invalidations.
This preserves ordering with the mapped window and the invalidate poll.
The rest of the writes use the existing queue. These two waits can block
the issuing vCPU for up to 500 ms. They are a lab exception to Kayfabe's
vCPU rule and need design review before upstream integration.

## Verify concurrent NVIDIA guests and mapping isolation

The pve01 runners use stopped, tagged VMs 9908 and 9909 with 4096 MiB of RAM,
Q35, and the QEMU guest agent. They require the stock NVIDIA 595.91.07 open
kernel driver on both host and guests and the matching guest CUDA, NVENC,
NVDEC, and NVML libraries. Use the NVIDIA Debian 13 driver repository for
that version. The guest also needs Python 3, `pciutils`, and FFmpeg with
`hevc_nvenc` and CUDA hardware decoding. The runner records the FFmpeg builds on the host and guests. The output
hashes must agree even when package revisions differ.

Copy `h2_matmul_test.c` and `h2_big_memcpy_test.c` from this directory to
`/home/gputrial/trial` in each guest. Build them there with a C compiler.

```sh
cc -O2 -o h2-matmul h2_matmul_test.c -ldl -lm
cc -O2 -o h2-big-memcpy h2_big_memcpy_test.c -ldl -lm
```

On the host, run `cargo build -p kf-qemu --bin kf-h2` from the
repository root. Install the executable at an absolute path accessible to
`pve-nvgpu-trial`. The account needs access to the NVIDIA character devices
without supplementary groups. Then install the DKMS module as described below.
Run both checks as root from this directory.

```sh
revision=$(git rev-parse HEAD)
python3 nvidia_pair.py --dkms --revision "$revision" /path/to/kf-h2
python3 nvidia_pair.py --dkms --isolation --revision "$revision" /path/to/kf-h2
```

Use the revision that staged the controller and module when running outside
the checkout. For the 3080, add `--gpu-name "NVIDIA GeForce RTX 3080"`. The runner prints that revision, controller and module hashes,
the packaged QEMU executable and its hash, and the loaded NVIDIA version.

The first run requires distinct GPU UUIDs and checks overlap of paired CUDA,
DMA, NVENC, and NVDEC commands. It measures the offset between guest and host monotonic clocks with
guest-agent samples before and after the run. It repeats CUDA and DMA commands and checks overlap between individual
command intervals after accounting for the clock sample bounds. Each guest
opens one encoder and one hardware decoder per workload suite. Command timing measures application execution. Both guests
check every value in a 1024-by-1024 FP32 matrix multiplication and every
byte in a 64 MiB DMA round trip. The input depends on the guest and the word's
offset. Both guests also run a
250-frame HEVC encode and decode. The video stream and the software and
hardware frame hashes must match the native A2000 reference. The runner removes
and recreates the second device during a checked CUDA loop in the first guest.
It verifies that the first guest made progress during that interval and that
the restarted guest passes the complete workload again.

The isolation run uses the synthetic PCI identity with the live Kayfabe
windows. Both guests write different markers at the same guest-visible
PRAMIN, BAR1, and BAR2 addresses. Each guest must read its own values after
both writes. The surviving guest repeats the read after peer teardown.

On a native A2000 with the same driver, run
`python3 workload_probe.py --native` to regenerate the reference hashes.
The command prints the FFmpeg version and build options before the video
checks. Keep its output with the guest results.

Stop the VM and recreate its mediated device after a controller failure
or a closed VFIO attachment. The pair runner watches the controller and
stops the affected VM if the process exits unexpectedly. For normal teardown
it verifies that QEMU has stopped before releasing the RAM or device. If
Proxmox cannot confirm the stop, the runner preserves the backing for recovery.
Guest-initiated reboot has no H2 device-reset path.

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
and `modprobe` loaded it.

The initial A2000 acceptance at `08f55aac` used Proxmox QEMU package `11.1.3-4`,
kernel `7.0.14-31-pve`, and stock NVIDIA `595.91.07` on host and guests.
The guest driver enumerated the A2000 and passed the CUDA, exact DMA,
and native-reference HEVC checks. Both guests then passed the workloads
concurrently from a fresh DKMS install, with 12.15 seconds of workload
overlap. The surviving guest passed 15 CUDA and DMA iterations during
the 27.3-second peer restart. The second guest then passed all workloads again.
The independent PRAMIN, BAR1, and BAR2 markers also passed after peer teardown.
The hardened acceptance at `c87eee95` used the same host, kernel, QEMU and
NVIDIA versions. Both guests passed the full matrix check, byte-exact DMA,
and the three HEVC hashes. The individual command interval overlaps were
at least 1.674 s for CUDA, 0.982 s for DMA, 5.566 s for NVENC, and 2.427 s for
NVDEC after accounting for monotonic clock sampling. VM 9908 completed 14
checked CUDA and DMA iterations during the 29.3 s restart. VM 9909 passed
the workloads again after restart. The native control ran FFmpeg
`7.1.5-0+deb13u1` and the guests ran `7.1.6-0+deb13u1`. Both produced the
reference hashes.

The RTX 3080 run at `084b4558` used the same host, packaged QEMU, kernel,
and NVIDIA driver. The native 3080 reproduced all three HEVC hashes. Both
guests passed the CUDA, 64 MiB DMA, and HEVC checks. The minimum command
overlaps were 1.436 s for CUDA, 0.571 s for DMA, 2.281 s for NVENC, and
1.567 s for NVDEC. The survivor completed 17 iterations during a 29.0 s
peer restart. The restarted guest passed the full workload again.

The first 3080 attempt exposed an Ampere Falcon start race. A 1–1.2 ms
controller receive delay reproduced the guest reading the old halt bit
before the shadow published WPR2. H2 now masks the stale bit while the
start is queued. The start write remains asynchronous. The guest
initialized with the fix under the same controller delay.

Secure Boot enforcement and production performance remain untested.

The first driver boot failed the BAR0 window test. An asynchronous PRAMIN
base write let the guest read the old window. Acknowledging that write
advanced boot to the copy-engine test. Acknowledging MMU invalidate writes
made the new request visible before guest polling. After those ordering
changes, `nvidia-smi -L` listed the A2000 but `cuInit` still returned `3`.
The driver read the link capability at offset `0x84` in QEMU's NVIDIA PCI
configuration mirror. Placing the PCI Express capability at `0x78` provided
the expected link capability and let CUDA initialize.
