//! ABOUTME: Test Kayfabe's NVIDIA RM import of one VFIO-pinned guest RAM page.
//! ABOUTME: Release the RM object before closing the experiment's VFIO page lease.

use std::ffi::CString;

use kf_host::HostRm;
use kf_linux_raw::{
    Backing, CachePolicy, CharDevice, DevDir, HostOffset, HostPageSize, HostProt, MappedRegion,
    ioctl,
};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [control_name, address] = args.as_slice() else {
        return Err("usage: kf-h2-dma-import CONTROL_DEVICE_NAME IOVA_HEX".into());
    };
    let iova = u64::from_str_radix(address.trim_start_matches("0x"), 16)?;
    let dev = DevDir::open(c"/dev")?;
    let control = CharDevice::openat(&dev, &CString::new(control_name.as_str())?)?;
    let mut page_address = iova.to_ne_bytes();
    let pin = ioctl::write(b'K', 0x20, page_address.len())?;
    control.ioctl(pin, &mut page_address, &mut [])?;

    let page_size = HostPageSize::query();
    let size = page_size.bytes();
    let view = MappedRegion::map(
        Backing::DeviceFile {
            fd: control.as_fd(),
        },
        size,
        HostProt::ReadWrite,
        CachePolicy::WriteBack,
        page_size,
    )?;
    let rm = HostRm::open(&dev, kf_harness::gate_gpu(), &kf_chip::choose_host_classes)
        .map_err(|error| error.to_string())?;
    let object = rm
        .alloc_os_descriptor(&view, HostOffset::ZERO, size)
        .map_err(|error| format!("Guest page OS descriptor: {error:?}"))?;
    println!("Kayfabe RM imported {size} bytes from guest IOVA {iova:#x}");
    rm.free(object)
        .map_err(|error| format!("Free guest page OS descriptor: {error:?}"))?;
    println!("Kayfabe RM released the guest page descriptor");
    Ok(())
}
