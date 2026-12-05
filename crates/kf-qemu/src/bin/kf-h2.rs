//! ABOUTME: Open the Kayfabe GPU device for a standalone H2 controller.
//! ABOUTME: Derive the mediated-device layout and attach Kayfabe interrupt sources.

use std::ffi::CString;

use kf_linux_raw::{CharDevice, DevDir, ioctl};
use kf_qemu::device::{Config, Device, MSIX_VECTORS, UNMAPPED_READS_ZERO_DEFAULT};

#[path = "kf-h2/register_unsafe.rs"]
mod register_unsafe;

const MIB: u64 = 1024 * 1024;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let (minor, driver, vm_id, control, serve, ram) = match args.as_slice() {
        [mode, minor, driver, vm_id] if mode == "--describe" => {
            (minor, driver, vm_id, None, false, None)
        }
        [mode, minor, driver, vm_id, control] if mode == "--bind-irqs" => {
            (minor, driver, vm_id, Some(control.as_str()), false, None)
        }
        [mode, minor, driver, vm_id, control] if mode == "--serve-registers" => {
            (minor, driver, vm_id, Some(control.as_str()), true, None)
        }
        [mode, minor, driver, vm_id, control, backing, low_bytes]
            if mode == "--serve-registers" =>
        {
            (
                minor,
                driver,
                vm_id,
                Some(control.as_str()),
                true,
                Some((std::path::Path::new(backing), low_bytes.parse()?)),
            )
        }
        _ => {
            return Err(concat!(
                "Usage: kf-h2 --describe GPU_MINOR GUEST_DRIVER VM_UUID\n",
                "       kf-h2 --bind-irqs GPU_MINOR GUEST_DRIVER VM_UUID CONTROL_DEVICE_NAME\n",
                "       kf-h2 --serve-registers GPU_MINOR GUEST_DRIVER VM_UUID CONTROL_DEVICE_NAME [RAM_FILE LOW_RAM_BYTES]",
            )
            .into());
        }
    };

    let config = Config {
        gpu_minor: minor.parse()?,
        fb_mb: 1536,
        bar1_bytes: 128 * MIB,
        bar2_bytes: 32 * MIB,
        guest_driver: Some(driver.to_owned()),
        display: false,
        x11_dispsw: false,
        display_broker: false,
        display_broker_vram: Default::default(),
        gop: false,
        display_max_fps: 0,
        channel_budget: 0,
        gop_efi: None,
        gpu_uuid: None,
        vm_id: Some(vm_id.to_owned()),
        pci_devfn: 0,
        windows_support: false,
        report_utilization: false,
        unmapped_reads_zero: UNMAPPED_READS_ZERO_DEFAULT,
    };
    let device = Device::realize(&config)?;
    let result = if let Some(name) = control {
        let dev = DevDir::open(c"/dev")?;
        let control = CharDevice::openat(&dev, &CString::new(name)?)?;
        bind_irqs(&device, &control)?;
        if serve {
            return register_unsafe::serve(device, control, ram);
        }
        println!("bound {MSIX_VECTORS} Kayfabe interrupt eventfds");
        std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink())
            .map(|_| ())
            .map_err(Into::into)
    } else {
        describe(&device, &config);
        Ok(())
    };
    device.stop();
    result
}

fn describe(device: &Device, config: &Config) {
    let pci = device.identity.pci;
    println!(
        "PCI {:04x}:{:04x} subsystem {:04x}:{:04x} class {:06x} revision {:02x}",
        pci.vendor, pci.device, pci.subsystem_vendor, pci.subsystem, pci.class, pci.revision
    );
    let layout = device.memory_map(config.bar1_bytes, config.bar2_bytes);
    println!(
        "BAR0={} BAR1={} BAR2={} bytes",
        layout.bar0_bytes, layout.bar1_bytes, layout.bar2_bytes
    );
    for region in layout.regions {
        println!("{region:?}");
    }
}

fn bind_irqs(device: &Device, control: &CharDevice) -> Result<(), Box<dyn std::error::Error>> {
    let mut binding = [0; 8];
    let request = ioctl::write(b'K', 0x22, binding.len())?;
    for vector in 0..MSIX_VECTORS {
        let fd = device
            .irq_fd(vector)
            .ok_or("Missing Kayfabe interrupt source")?;
        binding[..4].copy_from_slice(&u32::try_from(vector)?.to_ne_bytes());
        binding[4..].copy_from_slice(&fd.to_ne_bytes());
        control.ioctl(request, &mut binding, &mut [])?;
    }
    Ok(())
}
