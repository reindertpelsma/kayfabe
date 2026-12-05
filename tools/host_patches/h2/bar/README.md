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
`/dev/kayfabe_h2_bar`. Its file descriptor closes on exit, which selects the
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

This experiment covers mapped BAR replacement and controller exit with
kernel-owned test pages. GPU DMA import, NVIDIA device emulation, doorbell
delivery, and DKMS packaging belong to later H2 work.

## Results on pve01, 2026-12-05

All runs used the packaged Proxmox QEMU and kernel 7.0.14-31-pve. Test VM 9908
used a memfd shared memory backend. Each result answers one `To prove first`
question in `docs/design/V3_VFIO_USER_FRONTEND.md` §2 option 0.

1. **BAR replacement (design question 2): PASS.** The guest kept one mapping
   while the controller switched the backing page (`scratch, a, b, a,
   scratch, b, scratch`), including on controller exit. The module reported no
   VFIO BAR reads, so no guest access used the slow path.
2. **Mapped doorbell (question 3): PASS with a finding.** Stock QEMU sent no
   `VFIO_DEVICE_IOEVENTFD` request for the mdev BAR. All 4096 guest doorbell
   writes reached the controller through one mapped page instead. An
   unmodified QEMU therefore delivers mdev doorbells by polling a mapped
   page, not by ioeventfd.
3. **VFIO DMA import (question 1): PASS for file-backed guest pages.** The
   module pinned one guest page by IOVA with `vfio_pin_pages`. The
   unprivileged controller mapped it, an unprivileged CUDA client registered
   it, and the GPU wrote 4096 bytes that the guest verified. Guest anonymous
   pages are rejected on purpose (question 4): inserting them into the
   controller mapping would give an unprivileged process access it does not
   already own. The guard refused the anonymous page in a negative test.
4. **NVIDIA device page aliasing: PASS.** The controller mapped one page of
   its own RM device-local allocation write-combined, filled it with a
   pattern, and published the PFN into the same guest BAR1 mapping through
   `H2_MAP_GPU_PAGE`. The module accepted only a device PFN that the
   controller itself mapped (question 4 guard). The guest read the pattern
   from the whole page through the unmodified QEMU mapping, and returned to
   the scratch page after the controller dropped the source mapping.

Not yet covered: NVIDIA device emulation, interrupts, DKMS packaging, and
Secure Boot signing.
