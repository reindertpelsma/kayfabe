//! ABOUTME: Serve H2 trapped BAR0 accesses using the Kayfabe device's register model.
//! ABOUTME: Keep the kernel shadow mapping alive through the device's lifetime.

use std::fs::OpenOptions;
use std::io::Read;
use std::os::fd::{AsFd, AsRawFd};
use std::path::Path;

use kf_linux_raw::{Backing, CachePolicy, CharDevice, HostPageSize, HostProt, MappedRegion, ioctl};
use kf_qemu::{
    device::Device,
    raw_unsafe::{BackendFd, RawRegion},
};

pub(super) fn serve(
    device: Device,
    control: CharDevice,
    ram: Option<(&Path, u64)>,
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
    let _ram = ram
        .map(|(path, low)| GuestRam::open(&device, path, low))
        .transpose()?;

    let mut setup = [0; 44];
    setup[..4].copy_from_slice(&u32::try_from(bytes)?.to_ne_bytes());
    let rules = device.h2_firmware_writebacks();
    setup[4..8].copy_from_slice(&u32::try_from(rules.len())?.to_ne_bytes());
    for ((offset, preserve, fixed), slot) in rules.into_iter().zip(setup[8..].chunks_exact_mut(12))
    {
        slot[..4].copy_from_slice(&offset.to_ne_bytes());
        slot[4..8].copy_from_slice(&preserve.to_ne_bytes());
        slot[8..].copy_from_slice(&fixed.to_ne_bytes());
    }
    kf_qemu::failclosed::install();
    std::thread::scope(|scope| {
        let result = (|| {
            let loops: [(&str, fn(&Device)); 4] = [
                ("h2-drainer", Device::drainer_loop),
                ("h2-worker-0", Device::worker_loop),
                ("h2-worker-1", Device::worker_loop),
                ("h2-vamgr", Device::va_loop),
            ];
            for (name, run) in loops {
                let device = &device;
                std::thread::Builder::new()
                    .name(name.to_owned())
                    .spawn_scoped(scope, move || run(device))?;
            }
            control.ioctl(ioctl::write(b'K', 0x23, setup.len())?, &mut setup, &mut [])?;
            println!("serving {bytes} BAR0 register bytes");
            forward_writes(
                &device,
                std::fs::File::from(control.as_fd().try_clone_to_owned()?),
            )
        })();
        device.stop();
        result
    })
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
    mut source: impl Read,
) -> Result<(), Box<dyn std::error::Error>> {
    let mut record = [0; 16];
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
        let value = u64::from_ne_bytes(record[8..].try_into()?);
        device.bar0_write(offset, value, width);
    }
}
