//! ABOUTME: Open the Kayfabe GPU device for a standalone H2 controller.
//! ABOUTME: Report the PCI identity and BAR layout for the mediated device.

use kf_qemu::device::{Config, Device, UNMAPPED_READS_ZERO_DEFAULT};

const MIB: u64 = 1024 * 1024;

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [mode, minor, driver, vm_id] = args.as_slice() else {
        return Err("Usage: kf-h2 --describe GPU_MINOR GUEST_DRIVER VM_UUID".into());
    };
    if mode != "--describe" || driver.is_empty() || vm_id.is_empty() {
        return Err("Expected --describe and a nonempty guest driver and VM identity".into());
    }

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
    device.stop();
    Ok(())
}
