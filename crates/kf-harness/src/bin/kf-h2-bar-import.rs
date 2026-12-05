//! ABOUTME: Expose one NVIDIA framebuffer page to the experimental H2 BAR.
//! ABOUTME: Drop the source mapping on request to test kernel revocation.

use std::ffi::CString;

use kf_host::HostRm;
use kf_linux_raw::{CachePolicy, CharDevice, DevDir, HostOffset, HostPageSize};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let [control_name] = args.as_slice() else {
        return Err("usage: kf-h2-bar-import CONTROL_DEVICE_NAME".into());
    };
    let dev = DevDir::open(c"/dev")?;
    let control = CharDevice::openat(&dev, &CString::new(control_name.as_str())?)?;
    let rm = HostRm::open(&dev, kf_harness::gate_gpu(), &kf_chip::choose_host_classes)
        .map_err(|error| error.to_string())?;
    let bytes = 64 << 10;
    let memory = rm
        .alloc_device_local(bytes)
        .map_err(|error| format!("Allocate framebuffer: {error:?}"))?;
    let (node, view) = rm
        .map_cpu(memory, bytes, CachePolicy::WriteCombining)
        .map_err(|error| format!("Map framebuffer: {error:?}"))?;
    for offset in (0..HostPageSize::query().bytes()).step_by(4) {
        view.store_u32(HostOffset::new(offset), 0x5a5a_5a5a)?;
    }
    kf_linux_raw::release_fence();
    if view.load_u32(HostOffset::ZERO)? != 0x5a5a_5a5a {
        return Err("Framebuffer test page did not preserve the pattern".into());
    }
    control.mirror_h2_bar_page(&view)?;
    println!("published NVIDIA framebuffer page");
    let mut line = String::new();
    std::io::stdin().read_line(&mut line)?;
    drop(view);
    println!("dropped NVIDIA framebuffer mapping");
    drop(node);
    rm.free(memory)
        .map_err(|error| format!("Free framebuffer: {error:?}"))?;
    Ok(())
}
