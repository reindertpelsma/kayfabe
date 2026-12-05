//! ABOUTME: Serve H2 trapped BAR0 accesses using the Kayfabe device's register model.
//! ABOUTME: Keep the kernel shadow mapping alive through the device's lifetime.

use std::io::Read;

use kf_linux_raw::{Backing, CachePolicy, CharDevice, HostPageSize, HostProt, MappedRegion, ioctl};
use kf_qemu::{device::Device, raw_unsafe::RawRegion};

pub(super) fn serve(device: Device, control: CharDevice) -> Result<(), Box<dyn std::error::Error>> {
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

    let mut size = u32::try_from(bytes)?.to_ne_bytes();
    control.ioctl(ioctl::write(b'K', 0x23, size.len())?, &mut size, &mut [])?;
    println!("serving {bytes} BAR0 register bytes");
    let result = forward_writes(
        &device,
        std::fs::File::from(control.as_fd().try_clone_to_owned()?),
    );
    device.stop();
    result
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
