//! ABOUTME: Open the Kayfabe GPU device for a standalone H2 controller.
//! ABOUTME: Derive the mediated-device layout and attach Kayfabe interrupt sources.

use std::{ffi::CString, path::Path};

use kf_linux_raw::{CharDevice, DevDir, ioctl};
use kf_qemu::device::{Config, Device, MSIX_VECTORS, UNMAPPED_READS_ZERO_DEFAULT};

#[path = "kf-h2/register_unsafe.rs"]
mod register_unsafe;

const MIB: u64 = 1024 * 1024;

enum Mode<'a> {
    Describe,
    BindIrqs(&'a str),
    Serve {
        control: &'a str,
        windows: bool,
        nvidia: bool,
        ram: Option<(&'a Path, u64)>,
    },
}

const USAGE: &str = concat!(
    "Usage: kf-h2 --describe GPU_MINOR GUEST_DRIVER VM_UUID\n",
    "       kf-h2 --bind-irqs GPU_MINOR GUEST_DRIVER VM_UUID CONTROL_DEVICE_NAME\n",
    "       kf-h2 (--serve-registers | --serve-windows | --serve-nvidia) GPU_MINOR GUEST_DRIVER VM_UUID CONTROL_DEVICE_NAME [RAM_FILE LOW_RAM_BYTES]",
);

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [mode, minor, driver, vm_id, options @ ..] = args.as_slice() else {
        return Err(USAGE.into());
    };
    let mode = match (mode.as_str(), options) {
        ("--describe", []) => Mode::Describe,
        ("--bind-irqs", [control]) => Mode::BindIrqs(control),
        ("--serve-registers" | "--serve-windows", [control]) => Mode::Serve {
            control,
            windows: mode == "--serve-windows",
            nvidia: false,
            ram: None,
        },
        ("--serve-registers" | "--serve-windows" | "--serve-nvidia", [control, backing, low]) => {
            Mode::Serve {
                control,
                windows: mode != "--serve-registers",
                nvidia: mode == "--serve-nvidia",
                ram: Some((Path::new(backing), low.parse()?)),
            }
        }
        _ => return Err(USAGE.into()),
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
    let result = match mode {
        Mode::Describe => {
            describe(&device, &config);
            Ok(())
        }
        Mode::BindIrqs(name) => {
            let control = open_control(name)?;
            bind_irqs(&device, &control)?;
            println!("bound {MSIX_VECTORS} Kayfabe interrupt eventfds");
            std::io::copy(&mut std::io::stdin().lock(), &mut std::io::sink())
                .map(|_| ())
                .map_err(Into::into)
        }
        Mode::Serve {
            control,
            windows,
            nvidia,
            ram,
        } => {
            let control = open_control(control)?;
            bind_irqs(&device, &control)?;
            return register_unsafe::serve(
                device,
                control,
                ram,
                windows.then_some((config.bar1_bytes, config.bar2_bytes)),
                nvidia,
            );
        }
    };
    device.stop();
    result
}

fn open_control(name: &str) -> Result<CharDevice, Box<dyn std::error::Error>> {
    let dev = DevDir::open(c"/dev")?;
    Ok(CharDevice::openat(&dev, &CString::new(name)?)?)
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
