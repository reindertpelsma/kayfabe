//! ABOUTME: Serve H2 trapped BAR0 accesses using the Kayfabe device's register model.
//! ABOUTME: Keep the kernel shadow mapping alive through the device's lifetime.

use std::fs::OpenOptions;
use std::io::Read;
use std::os::fd::{AsFd, AsRawFd};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};

use kf_linux_raw::{Backing, CachePolicy, CharDevice, HostPageSize, HostProt, MappedRegion, ioctl};
use kf_qemu::{
    device::Device,
    raw_unsafe::{BackendFd, RawRegion},
};

type ServiceLoop = (&'static str, fn(&Device));

const SERVICE_LOOPS: [ServiceLoop; 4] = [
    ("kf3-drainer", Device::drainer_loop),
    ("kf3-worker0", Device::worker_loop),
    ("kf3-worker1", Device::worker_loop),
    ("kf3-vamgr", Device::va_loop),
];

pub(super) fn serve(
    device: Device,
    control: CharDevice,
    ram: Option<(&Path, u64)>,
    windows: Option<(u64, u64)>,
    nvidia: bool,
) -> Result<(), Box<dyn std::error::Error>> {
    let bytes = device.identity.bar0_bytes;
    let shadow = MappedRegion::map(
        Backing::DeviceFile {
            fd: control.as_fd(),
        },
        bytes,
        HostProt::ReadWrite,
        CachePolicy::WriteBack,
        HostPageSize::query(),
    )?;
    // Drop the device, including its shadow region, before unmapping the backing.
    let device = device;
    let span = shadow.host_span();
    // SAFETY: the exact span is writable and remains mapped until after the device drops.
    // The kernel publishes reads from the same backing while the controller holds the FD.
    device.attach_shadow(0, unsafe { RawRegion::adopt(span.as_ptr(), span.len()) });
    device.seal_shadow();
    if let Some((bar1, bar2)) = windows {
        bind_windows(&device, &control, bar1, bar2)?;
        bind_timer(&device, &control)?;
        if nvidia {
            set_identity(&device, &control)?;
        }
    }
    let _ram = ram
        .map(|(path, low)| GuestRam::open(&device, path, low))
        .transpose()?;

    let mut setup = [0; 64];
    setup[..4].copy_from_slice(&u32::try_from(bytes)?.to_ne_bytes());
    if windows.is_some() {
        setup[8..12].copy_from_slice(&u32::try_from(device.mem.pramin_reg.offset)?.to_ne_bytes());
        setup[12..16]
            .copy_from_slice(&u32::try_from(device.mem.port.regs().trigger)?.to_ne_bytes());
    }
    let rules = device.h2_firmware_writebacks();
    let (slots, _) = setup[16..52].as_chunks_mut::<12>();
    if rules.len() > slots.len() {
        return Err("Too many H2 firmware writeback rules".into());
    }
    let count = u32::try_from(rules.len())?;
    for ((offset, preserve, fixed), slot) in rules.into_iter().zip(slots) {
        slot[..4].copy_from_slice(&offset.to_ne_bytes());
        slot[4..8].copy_from_slice(&preserve.to_ne_bytes());
        slot[8..].copy_from_slice(&fixed.to_ne_bytes());
    }
    setup[4..8].copy_from_slice(&count.to_ne_bytes());
    if let Some((offset, start, halted)) = device.h2_falcon_completion() {
        setup[52..56].copy_from_slice(&offset.to_ne_bytes());
        setup[56..60].copy_from_slice(&start.to_ne_bytes());
        setup[60..64].copy_from_slice(&halted.to_ne_bytes());
    }
    kf_qemu::failclosed::install();
    let stopping = AtomicBool::new(false);
    std::thread::scope(|scope| {
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            for (name, run) in SERVICE_LOOPS {
                let device = &device;
                let stopping = &stopping;
                std::thread::Builder::new()
                    .name(name.to_owned())
                    .spawn_scoped(scope, move || {
                        run(device);
                        if !stopping.load(Ordering::Acquire) {
                            eprintln!("H2 service thread {name} exited unexpectedly");
                            std::process::abort();
                        }
                    })?;
            }
            control.ioctl(ioctl::write(b'K', 0x23, setup.len())?, &mut setup, &mut [])?;
            println!("serving {bytes} BAR0 register bytes");
            forward_writes(
                &device,
                &control,
                std::fs::File::from(control.as_fd().try_clone_to_owned()?),
            )
        }));
        let Ok(result) = result else {
            eprintln!("H2 register service panicked");
            std::process::abort();
        };
        stopping.store(true, Ordering::Release);
        device.stop();
        result
    })
}

fn bind_windows(
    device: &Device,
    control: &CharDevice,
    bar1: u64,
    bar2: u64,
) -> Result<(), Box<dyn std::error::Error>> {
    let layout = device.memory_map(bar1, bar2);
    for region in layout.regions {
        if region.how != kf_trap::memmap::Disposition::PlainRam {
            continue;
        }
        let bar = u32::from(region.bar.0);
        let span = device
            .window_address(bar, region.base, region.len)
            .ok_or("Kayfabe window does not cover the mapped VFIO aperture")?;
        let mut binding = [0; 24];
        // SAFETY: the module uses this address only while the device owns the window.
        // Its MMU notifier follows changes to the backing and revokes active aliases.
        let addr = unsafe { span.as_ptr() }.addr() as u64;
        binding[..8].copy_from_slice(&addr.to_ne_bytes());
        binding[8..16].copy_from_slice(&region.len.to_ne_bytes());
        binding[16..20].copy_from_slice(&bar.to_ne_bytes());
        binding[20..].copy_from_slice(&u32::try_from(region.base)?.to_ne_bytes());
        control.ioctl(
            ioctl::write(b'K', 0x24, binding.len())?,
            &mut binding,
            &mut [],
        )?;
        eprintln!("H2 mapped window {region:?}");
    }
    Ok(())
}

fn bind_timer(device: &Device, control: &CharDevice) -> Result<(), Box<dyn std::error::Error>> {
    let timer = device
        .timer
        .as_ref()
        .ok_or("Native NVIDIA timer is unavailable")?;
    let layout = timer.layout();
    let span = timer.view();
    let mut binding = [0; 24];
    // SAFETY: the source remains mapped for the device lifetime. The kernel revokes
    // the timer alias if an MMU notifier reports a change.
    let address = unsafe { span.as_ptr() }.addr() as u64;
    binding[..8].copy_from_slice(&address.to_ne_bytes());
    binding[8..12].copy_from_slice(&timer.bar0_base().to_ne_bytes());
    binding[12..16].copy_from_slice(&u32::try_from(layout.time_low)?.to_ne_bytes());
    binding[16..20].copy_from_slice(&u32::try_from(layout.time_high)?.to_ne_bytes());
    binding[20..].copy_from_slice(&u32::try_from(kf_trap::memmap::VF_USERMODE_PAGE)?.to_ne_bytes());
    control.ioctl(
        ioctl::write(b'K', 0x25, binding.len())?,
        &mut binding,
        &mut [],
    )?;
    Ok(())
}

fn set_identity(device: &Device, control: &CharDevice) -> Result<(), Box<dyn std::error::Error>> {
    let pci = device.identity.pci;
    let mut id = [0; 16];
    id[..2].copy_from_slice(&pci.vendor.to_ne_bytes());
    id[2..4].copy_from_slice(&pci.device.to_ne_bytes());
    id[4..6].copy_from_slice(&pci.subsystem_vendor.to_ne_bytes());
    id[6..8].copy_from_slice(&pci.subsystem.to_ne_bytes());
    let class_revision = (pci.class << 8) | u32::from(pci.revision);
    id[8..12].copy_from_slice(&class_revision.to_ne_bytes());
    let link_cap = pci.max_gen.number() | (pci.max_width << 4);
    id[12..].copy_from_slice(&link_cap.to_ne_bytes());
    control.ioctl(ioctl::write(b'K', 0x26, id.len())?, &mut id, &mut [])?;
    Ok(())
}

struct GuestRam<'a> {
    device: &'a Device,
    blocks: Vec<(u64, MappedRegion)>,
}

impl<'a> GuestRam<'a> {
    fn open(device: &'a Device, path: &Path, low: u64) -> Result<Self, Box<dyn std::error::Error>> {
        const ABOVE_4G: u64 = 1 << 32;
        let file = OpenOptions::new().read(true).write(true).open(path)?;
        let metadata = file.metadata()?;
        let bytes = metadata.len();
        if !metadata.is_file() || low == 0 || low > ABOVE_4G || low > bytes {
            return Err("Invalid Q35 guest RAM file or low RAM size".into());
        }
        let page = HostPageSize::query();
        // SAFETY: the borrowed fd remains open through adoption, which duplicates it.
        let backing = unsafe { BackendFd::adopt(file.as_raw_fd()) }
            .ok_or("Could not adopt the guest RAM file")?;
        let mut ram = GuestRam {
            device,
            blocks: Vec::new(),
        };
        for (gpa, offset, len) in [(0, 0, low), (ABOVE_4G, low, bytes - low)] {
            if len == 0 {
                continue;
            }
            let view = MappedRegion::map(
                Backing::SharedFile {
                    fd: file.as_fd(),
                    offset,
                },
                len,
                HostProt::ReadWrite,
                CachePolicy::WriteBack,
                page,
            )?;
            let span = view.host_span();
            // SAFETY: GuestRam unregisters all its blocks in Drop before dropping these maps.
            let region = unsafe { RawRegion::adopt(span.as_ptr(), span.len()) };
            device.ram_add(gpa, region, Some(backing.clone()), offset);
            ram.blocks.push((gpa, view));
        }
        Ok(ram)
    }
}

impl Drop for GuestRam<'_> {
    fn drop(&mut self) {
        for (gpa, _) in &self.blocks {
            self.device.ram_del(*gpa);
        }
    }
}

fn forward_writes(
    device: &Device,
    control: &CharDevice,
    mut source: impl Read,
) -> Result<(), Box<dyn std::error::Error>> {
    let mut record = [0; 24];
    let ack = ioctl::write(b'K', 0x27, 8)?;
    loop {
        match source.read(&mut record) {
            Ok(0) => return Ok(()),
            Ok(bytes) if bytes == record.len() => {}
            Ok(_) => return Err("Incomplete H2 BAR0 write record".into()),
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error.into()),
        }
        let offset = u64::from(u32::from_ne_bytes(record[..4].try_into()?));
        let width = u8::try_from(u32::from_ne_bytes(record[4..8].try_into()?))?;
        let value = u64::from_ne_bytes(record[8..16].try_into()?);
        device.bar0_write(offset, value, width);
        if record[16..] != [0; 8] {
            control.ioctl(ack, &mut record[16..], &mut [])?;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::SERVICE_LOOPS;

    #[test]
    fn every_h2_service_loop_uses_a_fail_closed_thread_name() {
        for (name, _) in SERVICE_LOOPS {
            assert!(kf_qemu::failclosed::is_service_thread(Some(name)), "{name}");
        }
    }
}
