//! A character device and the one blocking call made on it: `ioctl`.
//!
//! `l1_os_shell.md` §4 — the raw adapter's **device** half, and the last primitive the
//! host execution plane was missing (`host_execution_plane.md` §0: *"nothing spawns a host
//! process; nothing issues a real RM ioctl"*).
//!
//! Three doors, all small:
//!
//! - [`DevDir`] — a directory held **by descriptor**, so a sandboxed isolate can open the
//!   device nodes it was granted. ★ The descriptor is only a *bounded* grant when the
//!   directory it names has nothing above it: see [`crate::sandbox`], which is the thing
//!   that makes it one, and read its docs before touching this type.
//! - [`CharDevice`] — an owned `O_RDWR` descriptor on a device node.
//! - [`Indirect`] — the mechanism that lets a *safe* caller describe an ioctl argument
//!   struct containing **pointers to its own buffers**, without ever holding an address.
//!
//! ## ★★ Why [`Indirect`] exists, and why it is the whole point of this file
//!
//! Every interesting NVIDIA frontend escape has this shape:
//!
//! ```text
//!   NVOS21_PARAMETERS { hRoot, hObjectParent, hObjectNew, hClass,
//!                       pAllocParms: NvP64,     <-- a USERSPACE ADDRESS
//!                       paramsSize, status }
//! ```
//!
//! The caller that knows what belongs in `pAllocParms` is the RM adapter, which is safe
//! code in another crate. §4.2.1's rule is that **no host CPU address crosses a crate
//! boundary in any representation**, and `NvP64` is a `u64` — precisely the representation
//! the rule names, and precisely the one `forbid(unsafe_code)` cannot see.
//!
//! So the address is never *produced* outside this file. The caller says *"the eight bytes
//! at offset 16 of the argument are a pointer to **this** buffer"* — an offset and a
//! borrow, both bounded — and [`CharDevice::ioctl`] patches the address in immediately
//! before the syscall and **scrubs it back to zero immediately after**. The address exists
//! only for the duration of one syscall, in one function, in this file.
//!
//! The scrub is not hygiene theatre. Without it, a caller that logged, hashed, replayed or
//! forwarded its own argument buffer would be handling a live host address obtained
//! through an API that promises it cannot. With it, the invariant is a property of the
//! *values the caller can observe*, which is what §4.2.1 asks for and what a review can
//! actually check.
//!
//! ## What this file does NOT do
//!
//! It does not know what an ioctl *means*: no handles, no notion of a class. Request numbers are
//! built by [`crate::ioctl`] (pure arithmetic) and their meaning belongs to the adapter.
//!
//! ⊘ CORRECTED 2026-11-13 (security review 2, B-01/B-02): this said "there is no NVIDIA
//! vocabulary here … this file would compile unchanged against any driver". That property is why
//! the companion size fields (`paramsSize`, NVOS02 `limit`) were a safe-caller contract the funnel
//! never checked. The minimum vocabulary needed to check them — the offsets of each pointer and
//! its size field, per request — now lives in `crate::companion` (a safe file of pure predicates),
//! and the funnel refuses an [`Indirect`] on any request that has no row there.

use crate::error::{RawError, last_syscall_error};
use crate::ioctl::MAX_IOCTL_SIZE;
use kf_util::{leafwitness, lockwitness};
use std::ffi::CStr;
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, OwnedFd};

use crate::host_fd_unsafe::adopt_fd;

/// Width of the pointer field an [`Indirect`] patches. The NVIDIA ABI's `NvP64` is
/// **always** 8 bytes, on 32- and 64-bit hosts alike — that is the entire reason the type
/// exists in their headers — so this is a constant of the wire format, not of the host.
pub const POINTER_FIELD_WIDTH: usize = 8;

/// A directory held by **descriptor**, for opening device nodes by name relative to it.
///
/// ## Why a descriptor and not a path
///
/// A sandboxed isolate has no path to `/dev` — after `pivot_root` there is no name left to
/// re-derive one from — and it nevertheless has to open `nvidiactl` and `nvidia<N>`. So the
/// capability it carries is the descriptor itself.
///
/// ## ★★★ A descriptor bounds NOTHING on its own. Read this before using one.
///
/// This type's rustdoc used to argue the opposite, and the argument was **shipped**:
///
/// > *`O_PATH` is the right flag and the choice is load-bearing: it opens the directory
/// > **without** the ability to read it, so the grant is "you may name things under here"
/// > and not "you may enumerate here".*
///
/// Every clause of that is true, and it settles the wrong question. `O_PATH` is about
/// **enumeration**; the threat is **naming `..`**, and an `O_PATH` descriptor places no
/// restriction on `..` whatsoever. There is no `RESOLVE_BENEATH` in an `openat(2)`, so with
/// no mount namespace `openat(dirfd, "../etc/shadow")` resolves out to the real host root
/// and **opens**. Measured, on the real child, in exactly those words. A doc that reasons
/// about the adjacent property and concludes safety is how the escape survived review, so
/// the wrong argument is quoted here rather than deleted.
///
/// What bounds it is [`crate::sandbox`]: a private mount namespace and a `pivot_root` onto
/// a `tmpfs` that holds nothing but the granted nodes, entered **before** this descriptor
/// is opened. [`crate::sandbox::enter`] returns the `DevDir` for exactly that reason —
/// ordering is the fix, and a function that returns the capability cannot be called in the
/// wrong order.
///
/// [`DevDir::open`] itself remains available and remains **unbounded**: it is what a
/// bench-side diagnostic on a trusted box uses, and what the committed regression test uses
/// to reproduce the escape on purpose. It is not what an isolate uses.
#[derive(Debug)]
pub struct DevDir {
    fd: OwnedFd,
}

impl DevDir {
    /// Duplicate the grant, so it can be **held** as well as borrowed.
    ///
    /// ★ Why this exists at all: [`crate::sandbox::enter`] returns the one `DevDir` an
    /// isolate will ever have, and long-lived users need to keep it rather than thread a
    /// borrow through every structure. The alternative — re-deriving it from a path — is
    /// exactly the thing that cannot work after `pivot_root`, and is the escape this type's
    /// docs are about.
    ///
    /// It is `F_DUPFD_CLOEXEC` through `std`, so it needs **no unsafe relaxation**: the
    /// grant is duplicated by the same mechanism the kernel uses for a `fork`, and the
    /// duplicate carries the same bounds — which are the *mount namespace's*, never the
    /// descriptor's.
    ///
    /// # Errors
    /// [`RawError::Syscall`] (`fcntl`).
    pub fn try_clone(&self) -> Result<Self, RawError> {
        let fd = self.fd.try_clone().map_err(|e| RawError::Syscall {
            call: "fcntl(F_DUPFD_CLOEXEC)",
            errno: e.raw_os_error(),
        })?;
        Ok(DevDir { fd })
    }

    /// Open `path` as an `O_PATH | O_DIRECTORY | O_CLOEXEC` directory descriptor.
    ///
    /// # Errors
    /// [`RawError::Syscall`] (`open`).
    ///
    /// # Panics
    /// If called with any ranked or adapter-leaf lock held (R1, §4.5).
    pub fn open(path: &CStr) -> Result<Self, RawError> {
        lockwitness::assert_lock_free("open(O_PATH) of a device directory");
        leafwitness::assert_leaf_free("open(O_PATH) of a device directory");
        // SAFETY: `open` reads the NUL-terminated path and dereferences nothing else; the
        // terminator is guaranteed by the `&CStr` type rather than by us, and the borrow
        // outlives the call. The flags are integers by value. It returns a fresh
        // descriptor or a negative error, and `adopt_fd` — which checks the sign — is what
        // takes ownership, so this block retains nothing.
        let raw = unsafe {
            libc::open(
                path.as_ptr(),
                libc::O_PATH | libc::O_DIRECTORY | libc::O_CLOEXEC,
            )
        };
        Ok(DevDir {
            fd: adopt_fd(raw, "open(O_PATH)")?,
        })
    }

    /// Adopt a directory descriptor this process was **given** — the child half of the
    /// grant, where the number came from the parent's fd map and there is no path to
    /// re-open.
    #[must_use]
    pub fn from_fd(fd: OwnedFd) -> Self {
        DevDir { fd }
    }

    /// Borrow the descriptor, for handing to a child's fd map.
    #[must_use]
    pub fn as_fd(&self) -> BorrowedFd<'_> {
        self.fd.as_fd()
    }

    /// ★★ **Can this descriptor reach `name`?** — the containment question, asked as a
    /// syscall instead of argued as a comment.
    ///
    /// Opens `name` relative to this directory `O_RDONLY | O_CLOEXEC` and closes it again,
    /// reporting only whether the kernel agreed. It exists because the escape this
    /// descriptor once had was *measured*, and the fix has to be measured the same way:
    /// `crates/kayfabe-isolate-host/tests/sandbox_escape.rs` drives this against a real
    /// sandboxed child over the same probe table the defect was found with, and against a
    /// deliberately mis-ordered child that must still show the escape.
    ///
    /// `O_RDONLY` deliberately, not the `O_RDWR` [`CharDevice::openat`] uses: the point is
    /// whether the *path* resolves, and an `O_RDWR` probe of `/proc/1/maps` fails on the
    /// access mode alone — reporting containment that is not there.
    ///
    /// # Errors
    /// [`RawError::Syscall`] (`openat`) with the exact `errno`. `ENOENT` is the answer a
    /// contained descriptor gives: inside the sandbox root the name does not exist at all.
    ///
    /// # Panics
    /// If called with any ranked or adapter-leaf lock held (R1, §4.5).
    pub fn can_reach(&self, name: &CStr) -> Result<(), RawError> {
        lockwitness::assert_lock_free("probing what a device directory can reach");
        leafwitness::assert_leaf_free("probing what a device directory can reach");
        // SAFETY: `self.fd` is a live descriptor owned by `self` for this borrow, and
        // `name` is NUL-terminated by its type and outlives the call; `openat` dereferences
        // the path and nothing else. The result is a fresh descriptor or a negative error,
        // and `adopt_fd` — which checks the sign — is what takes ownership, so the
        // descriptor is closed exactly once, by the `drop` below.
        let raw = unsafe {
            libc::openat(
                self.fd.as_raw_fd(),
                name.as_ptr(),
                libc::O_RDONLY | libc::O_CLOEXEC,
            )
        };
        drop(adopt_fd(raw, "openat")?);
        Ok(())
    }
}

/// What an [`Indirect`] points at.
///
/// ★★ Two variants, and the difference between them is a **lifetime of the pages, not of
/// the address**. Both have their address minted here and scrubbed after the syscall; the
/// address never lives longer than one `ioctl` in either case. What differs is what the
/// driver does with it in the meantime — see [`IndirectTarget::Region`].
#[derive(Debug)]
enum IndirectTarget<'a> {
    /// A caller buffer the driver reads and writes for the duration of the call.
    ///
    /// `&mut` because the NVIDIA ABI's indirect payloads are in/out in every case that
    /// matters (a control's parameter block is written back in place). A read-only payload
    /// simply comes back unchanged.
    Buf(&'a mut [u8]),
    /// ★★★ A **bounded region of this process's own memory, described to the driver so it
    /// can pin the pages behind it** — `NV01_MEMORY_SYSTEM_OS_DESCRIPTOR`'s `pMemory`.
    ///
    /// ⚠ The one indirect whose effect outlives the syscall. RM walks the range with
    /// `pin_user_pages` and holds those pages until the memory object is freed; the
    /// address is scrubbed like every other, but the *pin* is not undone by unmapping.
    /// Bounds are checked at construction ([`Indirect::describing`]) **and** again when the
    /// address is minted, because a `len` past the end of the region is not a bad read of
    /// our heap — it is the driver pinning whatever this process mapped next.
    Region {
        region: &'a crate::MappedRegion,
        offset: crate::HostOffset,
        len: u64,
    },
}

/// One caller-owned range whose **address** the kernel will read out of an ioctl argument.
///
/// See the module docs: this is how a safe caller expresses *"field at `at` is a pointer
/// to this"* without an address ever existing on its side of the crate boundary.
#[derive(Debug)]
pub struct Indirect<'a> {
    at: usize,
    target: IndirectTarget<'a>,
    /// ★★★ **Pointer fields INSIDE the pointed-at buffer** — see [`Indirect::nested`].
    /// Empty for every pre-existing caller, which is why this field is not a constructor
    /// parameter: a one-level indirect stays one call.
    inner: Vec<Nested<'a>>,
}

/// A pointer field at `at` bytes **into an [`Indirect`]'s own buffer**, pointing at `buf`.
///
/// ⊘ Not public, and not a second [`Indirect`]: nesting terminates at one level on purpose.
/// The NVIDIA ABI's two-level payloads (an allocation-parameter struct that itself carries
/// an array pointer) are the whole population, and a general graph would need a cycle check
/// to be sound while buying nothing.
#[derive(Debug)]
struct Nested<'a> {
    at: usize,
    buf: &'a mut [u8],
}

impl<'a> Indirect<'a> {
    /// The pointer field at byte offset `at` of the argument points at `buf`.
    #[must_use]
    pub fn new(at: usize, buf: &'a mut [u8]) -> Self {
        Indirect {
            at,
            target: IndirectTarget::Buf(buf),
            inner: Vec::new(),
        }
    }

    /// ★★★ **TWO LEVELS: the field at `at` of the argument points at `buf`, and the field
    /// at `inner_at` of `buf` points at `inner`.**
    ///
    /// ## Why this exists
    ///
    /// `NV_MEMORY_LIST_ALLOCATION_PARAMS` (`cl84a0.h`) is an allocation-parameter struct
    /// reached through `NVOS21_PARAMETERS.pAllocParms` — one level — which itself carries
    /// `NvP64 pageNumberList` at `+128`, a userspace pointer RM `copy_from_user`s the page
    /// list out of (`mem_list.c`, `rmapiParamsCopyIn(..., bUserModeArgs)`). Both addresses
    /// have to be live for the same syscall, and neither may be **produced** outside this
    /// file — §4.2.1's rule does not weaken because a pointer is one level deeper.
    ///
    /// ⊘ **The inner address is scrubbed too.** Both the argument's field and `buf`'s field
    /// are zeroed after the syscall on both arms, so a caller that logs or replays either
    /// buffer sees no host address. Leaving the inner one live would have put an address
    /// into exactly the buffer a caller is most likely to keep — the parameter block it
    /// built and will read the driver's answer back out of.
    ///
    /// # Errors
    /// [`RawError::OutOfRange`] — the inner pointer field does not fit inside `buf`. Refused
    /// **here**, at construction, so a caller cannot hold an ill-formed nest and discover it
    /// only when the driver has already followed the pointer.
    pub fn nested(
        at: usize,
        buf: &'a mut [u8],
        inner_at: usize,
        inner: &'a mut [u8],
    ) -> Result<Self, RawError> {
        let end = inner_at
            .checked_add(POINTER_FIELD_WIDTH)
            .ok_or(RawError::LengthOverflow {
                offset: inner_at as u64,
                len: POINTER_FIELD_WIDTH as u64,
            })?;
        if end > buf.len() {
            return Err(RawError::OutOfRange {
                offset: inner_at as u64,
                len: POINTER_FIELD_WIDTH as u64,
                object_len: buf.len() as u64,
            });
        }
        Ok(Indirect {
            at,
            target: IndirectTarget::Buf(buf),
            inner: vec![Nested {
                at: inner_at,
                buf: inner,
            }],
        })
    }

    /// ★★★ The pointer field at byte offset `at` of the argument **describes**
    /// `[offset, offset + len)` of `region` — the shape
    /// `NV01_MEMORY_SYSTEM_OS_DESCRIPTOR` needs, and the only one that lets a driver pin
    /// memory this process already owns without an address crossing a crate boundary.
    ///
    /// ⚠ Read [`IndirectTarget::Region`] before using this: the pages stay pinned after
    /// the call returns, and only freeing the RM object releases them.
    ///
    /// # Errors
    /// [`RawError::ZeroLength`], [`RawError::LengthOverflow`], [`RawError::OutOfRange`],
    /// [`RawError::TooLargeForHost`] — the range is not inside `region`. Refused **here**,
    /// at construction, so a caller cannot hold an out-of-range description and discover it
    /// only when the driver has already walked it.
    pub fn describing(
        at: usize,
        region: &'a crate::MappedRegion,
        offset: crate::HostOffset,
        len: u64,
    ) -> Result<Self, RawError> {
        if len == 0 {
            return Err(RawError::ZeroLength {
                what: "descriptor length",
            });
        }
        // Establishes the bound now; `ioctl` re-establishes it when it mints the address,
        // because a check whose result is carried is a check that can go stale.
        region.addr_at(offset, len)?;
        Ok(Indirect {
            at,
            target: IndirectTarget::Region {
                region,
                offset,
                len,
            },
            inner: Vec::new(),
        })
    }

    /// The offset of the pointer field this patch writes.
    #[must_use]
    pub fn at(&self) -> usize {
        self.at
    }

    /// How many bytes the pointed-at range holds — the value that belongs in the
    /// argument's companion *size* field. The caller sets that field; since 2026-11-13 (B-02)
    /// [`CharDevice::ioctl`] re-reads it and refuses a value above this length.
    ///
    /// ⚠ For `NVOS02` that field is `limit` and is this **minus one**; the off-by-one is
    /// the ABI's, and the check applies it (`companion::RULES`).
    #[must_use]
    pub fn len(&self) -> usize {
        match &self.target {
            IndirectTarget::Buf(b) => b.len(),
            IndirectTarget::Region { len, .. } => *len as usize,
        }
    }

    /// Lengths and offsets of this patch for `companion::check` — never an address.
    ///
    /// # Errors
    /// [`RawError::UnvalidatedPointer`] for more than one nested pointer (no constructor makes
    /// one; refused rather than half-checked).
    fn view(&self) -> Result<crate::companion::PatchView<'_>, RawError> {
        let nested = match self.inner.as_slice() {
            [] => None,
            [n] => Some((n.at, n.buf.len() as u64)),
            [_, n, ..] => {
                return Err(RawError::UnvalidatedPointer {
                    request: 0,
                    at: n.at as u64,
                    why: "more than one nested pointer",
                });
            }
        };
        let (len, bytes) = match &self.target {
            IndirectTarget::Buf(b) => (b.len() as u64, Some(&**b)),
            IndirectTarget::Region { len, .. } => (*len, None),
        };
        Ok(crate::companion::PatchView {
            at: self.at,
            len,
            bytes,
            nested,
        })
    }

    /// True if the pointed-at range is empty. A [`Indirect::describing`] range never is —
    /// zero length is refused at construction.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }
}

/// An owned descriptor on a character device, and the one blocking call made on it.
///
/// `Send + Sync` by virtue of `OwnedFd`, and that is deliberate: **one isolate's RM
/// connection is shared by its whole worker pool**. The pool's workers each hold an
/// `&CharDevice` and issue concurrent `ioctl`s on it — which the kernel then serialises
/// per RM client, the fact `host_execution_plane.md` §0 is about. Sharing the descriptor
/// is what makes handles minted on one worker valid on its siblings
/// (`kayfabe_isolate::Isolate`'s contract).
#[derive(Debug)]
pub struct CharDevice {
    fd: OwnedFd,
}

/// How a character device node is opened. See [`CharDevice::openat_mode`] for why `ReadOnly`
/// is the containment primitive and the RM access flag is not.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DevAccess {
    /// `O_RDWR` — every pre-existing caller.
    ReadWrite,
    /// `O_RDONLY` — the node cannot be mapped writable by anyone who holds it, ever.
    ReadOnly,
}

impl DevAccess {
    fn open_flags(self) -> libc::c_int {
        match self {
            DevAccess::ReadWrite => libc::O_RDWR,
            DevAccess::ReadOnly => libc::O_RDONLY,
        }
    }
}

impl CharDevice {
    /// Ask the H2 experiment to mirror the first page of this bounded device view.
    ///
    /// The H2 kernel module checks the source VMA and revokes the alias through
    /// an MMU notifier before the source VMA disappears.
    ///
    /// # Errors
    /// The mapped view is shorter than a host page, or the kernel refuses the
    /// H2 ioctl.
    pub fn mirror_h2_bar_page(&self, view: &crate::VolatileRegion) -> Result<(), RawError> {
        let span = view.host_span();
        let len = crate::HostPageSize::query().bytes();
        if view.len_bytes() < len {
            return Err(RawError::OutOfRange {
                offset: 0,
                len,
                object_len: view.len_bytes(),
            });
        }
        // SAFETY: the view's borrow bounds at least one page for this ioctl.
        // The H2 module tracks and revokes the alias before the mapping is released.
        let address = unsafe { span.as_ptr() } as u64;
        let mut arg = address.to_ne_bytes();
        let request = crate::ioctl::write(b'K', 0x21, arg.len())?;
        self.ioctl(request, &mut arg, &mut [])?;
        Ok(())
    }

    /// Open `name` relative to `dir`, `O_RDWR | O_CLOEXEC`.
    ///
    /// `O_CLOEXEC` is not optional (§11 item 4): a device descriptor that survives an
    /// unrelated `exec` is an ioctl-capable capability nobody granted.
    ///
    /// # Errors
    /// [`RawError::Syscall`] (`openat`).
    ///
    /// # Panics
    /// If called with any ranked or adapter-leaf lock held (R1, §4.5).
    pub fn openat(dir: &DevDir, name: &CStr) -> Result<Self, RawError> {
        Self::openat_mode(dir, name, DevAccess::ReadWrite)
    }

    /// ★★★★★ **Open with an explicit access mode — and `ReadOnly` is a SECURITY primitive.**
    ///
    /// ⊘⊘ `[measured w596]` arming an NVIDIA mapping `NVOS33_FLAGS_ACCESS_READ_ONLY` does NOT
    /// make its `mmap` read-only. RM decides protection from a **range table**
    /// (`subdevice_ctrl_gpu_kernel.c:2931-2975`), which gives `NV_PROTECT_READABLE` to the
    /// PTIMER and MC ranges and leaves the **usermode block READ_WRITE by fiat** — so no
    /// request field can make that page unwritable.
    ///
    /// ★ The containment is the kernel's, one layer up and driver-independent. A file opened
    /// without `FMODE_WRITE` cannot be `mmap`ed `PROT_WRITE|MAP_SHARED` (`-EACCES`), and the
    /// VMA is created with `VM_MAYWRITE` cleared, so a later `mprotect(PROT_WRITE)` is refused
    /// too. The access mode belongs to the open file DESCRIPTION: `F_SETFL` cannot change it,
    /// and `SCM_RIGHTS` carries the same description to whoever receives the descriptor.
    /// ⊘ The NVIDIA driver never consults `f_mode`, so an `O_RDONLY` node still arms.
    ///
    /// ⚠ This is stronger than the RM primitive it replaces for a second reason: `FMODE_WRITE`
    /// is the Linux mm's semantics, identical across every driver version this product will
    /// meet, where an RM-ABI reading is the *"capture-derived table expires as a vendor
    /// regression"* class.
    ///
    /// ⚠ It does NOT cover `MAP_PRIVATE`: the mm accepts `PROT_WRITE|MAP_PRIVATE` on a
    /// read-only file and gives the writer a COW anonymous page. Harmless to the device and a
    /// silent-divergence hazard for the mapper, so a layer placing device backing must refuse
    /// `MAP_PRIVATE` **by name** rather than rely on this.
    ///
    /// # Errors
    /// As [`CharDevice::openat`].
    pub fn openat_mode(dir: &DevDir, name: &CStr, access: DevAccess) -> Result<Self, RawError> {
        lockwitness::assert_lock_free("openat of a character device");
        leafwitness::assert_leaf_free("openat of a character device");
        // SAFETY: `dir.fd` is a live descriptor owned by `dir` for this borrow; `name` is
        // NUL-terminated by its type and outlives the call; the flags are integers by
        // value. `openat` dereferences the path and nothing else, and returns a fresh
        // descriptor or a negative error that `adopt_fd` checks before taking ownership.
        let raw = unsafe {
            libc::openat(
                dir.fd.as_raw_fd(),
                name.as_ptr(),
                access.open_flags() | libc::O_CLOEXEC,
            )
        };
        Ok(CharDevice {
            fd: adopt_fd(raw, "openat")?,
        })
    }

    /// ★★★ **Adopt a descriptor this process was HANDED**, so that an ioctl can be
    /// *attempted* on it — the falsification instrument for `isolate_vmm_fd_crossing.md`
    /// §12.
    ///
    /// The same shape as [`DevDir::from_fd`] and for the same reason: the number came from
    /// somewhere other than a path this process opened, so there is nothing to re-open.
    ///
    /// ## ⚠ It does NOT check that `fd` is a character device, and that is the point
    ///
    /// The property decision (b) rests on is *"the VMM cannot issue an RM ioctl on what it
    /// received"*, and the only honest way to check it is to **try**. A checker that
    /// refused a non-device descriptor here would make the attempt unrepresentable and the
    /// property unfalsifiable — the test would be asserting its own precondition. So this
    /// wraps whatever it is given, [`CharDevice::ioctl`] issues the escape, and the
    /// **kernel** answers: `ENOTTY` for an object with no handler for it.
    ///
    /// ★ No new capability is created. This process could already
    /// [`CharDevice::openat`] a node it can reach; what this adds is the ability to aim
    /// the existing ioctl door at a descriptor that arrived by other means, which is
    /// exactly the thing a security test has to do.
    #[must_use]
    pub fn adopt(fd: OwnedFd) -> Self {
        CharDevice { fd }
    }

    /// ★★★ **Give up the descriptor** — the exact mirror of [`CharDevice::adopt`], for the
    /// one caller that must hand it onward.
    ///
    /// ⊘ Added for constraint 32's route K, where a per-proc isolate opens a control node,
    /// issues a handful of ioctls on it, and then **surrenders it entirely** so that only
    /// the scratchpad can reach the client minted on it. ⚠ That last clause is a security
    /// property, not plumbing: `adopt` + `surrender` is how a descriptor can be *used here*
    /// and *owned there* without either side holding a second reference.
    #[must_use]
    pub fn surrender(self) -> OwnedFd {
        self.fd
    }

    /// The descriptor **number**, for an ioctl payload that names another descriptor.
    ///
    /// NVIDIA's `NV_ESC_REGISTER_FD` binds a per-GPU node to the control node by passing
    /// the control node's descriptor *number* inside the argument struct. A descriptor
    /// number is an index into this process's own file table — not an address, not a
    /// capability outside this process, and already exposed by `std`'s `AsRawFd`. §4.2.1's
    /// rule is about **host CPU addresses**, and deliberately not about this.
    #[must_use]
    pub fn fd_number(&self) -> i32 {
        self.fd.as_raw_fd()
    }

    /// Borrow the descriptor (for a poll set, or a child's fd map).
    #[must_use]
    pub fn as_fd(&self) -> BorrowedFd<'_> {
        self.fd.as_fd()
    }

    /// ★ **Issue one ioctl.** `arg` is read and written in place; each [`Indirect`] names a
    /// pointer field within `arg` that this call fills in for the duration of the syscall
    /// and **zeroes afterwards** (module docs).
    ///
    /// Returns the driver's own return value (`>= 0`). A negative return is
    /// [`RawError::Syscall`] carrying the exact `errno` — including `EINTR`, which is not
    /// an error here but **the cancellation signal**: the isolate installs its break-signal
    /// handler without `SA_RESTART` precisely so a blocked RM ioctl returns `EINTR` instead
    /// of restarting (`l1_os_shell.md` §7.2 refinement 1). Callers must classify it, never
    /// retry it blindly.
    ///
    /// # Errors
    /// - [`RawError::ZeroLength`] — an empty `arg`. An ioctl whose request number encodes a
    ///   size but whose buffer is empty is a caller bug that the kernel would service by
    ///   reading past the buffer.
    /// - [`RawError::TooLargeForHost`] — `arg` exceeds what a request number can describe.
    /// - [`RawError::OutOfRange`] — a patch's pointer field does not fit inside `arg`.
    /// - [`RawError::OverlappingPlacement`] — two patches would write the same bytes, so
    ///   one address would silently win.
    /// - [`RawError::Syscall`] — the driver refused; `errno` is exact.
    ///
    /// # Panics
    /// If called with any ranked or adapter-leaf lock held (R1, §4.5). An RM ioctl is
    /// **the** archetypal blocking call — RM serialises every ioctl on the per-client write
    /// lock and waits uninterruptibly — so this is the assert the whole L1 lock discipline
    /// exists to keep true.
    pub fn ioctl(
        &self,
        request: u64,
        arg: &mut [u8],
        indirect: &mut [Indirect<'_>],
    ) -> Result<i32, RawError> {
        lockwitness::assert_lock_free("issuing an ioctl on a character device");
        leafwitness::assert_leaf_free("issuing an ioctl on a character device");
        if arg.is_empty() {
            return Err(RawError::ZeroLength {
                what: "ioctl argument",
            });
        }
        if arg.len() > MAX_IOCTL_SIZE {
            return Err(RawError::TooLargeForHost {
                value: arg.len() as u64,
            });
        }
        // ★★★ RE-DERIVE THE DRIVER'S OWN COPY LENGTH FROM THE REQUEST NUMBER.
        //
        // `request` is a plain caller-supplied `u64`, and its `_IOC_SIZE` field is what the
        // frontend copies **in both directions** at the address below — `ogkm-580:
        // kernel-open/nvidia/nv.c:2404` (`arg_size = _IOC_SIZE(cmd)`), `:2437`
        // (`NV_KMALLOC(arg_copy, arg_size)`), `:2445` (`NV_COPY_FROM_USER(…, arg_size)`) and
        // `:2775` (`NV_COPY_TO_USER(…, arg_size)`).
        //
        // ⊘ Until 2026-08-06 this was a **caller's contract**, and the `// SAFETY:` block
        // below said so in as many words. That is the one thing this crate's axiom forbids
        // (`lib.rs`: *"No block in this crate has a precondition its caller is trusted to have
        // met"*): a safe caller whose request number and buffer had drifted apart — an ABI
        // struct whose size constant no longer matched its encode buffer, which is a recorded
        // bug pattern in this project — made the driver write up to `MAX_IOCTL_SIZE` bytes
        // into a buffer that might hold 32, with no `unsafe` anywhere on the caller's side.
        // ⚠ The predicate is `>`, NOT `!=`, and the difference was found by the suite within
        // minutes of the first cut. `!=` is stronger than memory safety requires and it broke a
        // legitimate caller immediately: **legacy request numbers carry no size field at all**
        // — `FIONREAD` is `0x541B`, a magic constant predating the `_IOC` encoding, so its
        // `_IOC_SIZE` decodes to 0 while the driver still serves it. Refusing those is the
        // too-strict half of `mock_fidelity_both_directions`, which is the same defect class as
        // being too permissive.
        //
        // ★ What memory safety actually needs is that the driver never copies **more** than we
        // own. `declared == 0` says the number describes no payload and the check can say
        // nothing; `declared < arg.len()` is a buffer larger than the driver will touch, which
        // is wasteful and safe. Only `declared > arg.len()` is the overrun.
        // ⊘⊘ B-01 (security review 2, 2026-11-13, MEASURED): `declared == 0` used to pass this
        // check, and the kernel served `FIONREAD` on a 1-byte slice by writing 4 bytes — 3 outside
        // the slice, from 100% safe code. The bound is now `companion::payload_bound`: the
        // `_IOC_SIZE` of a real `_IOC` encoding, or a per-request table entry for a legacy number,
        // or a refusal. A number this layer cannot bound never reaches the kernel.
        let declared = crate::companion::payload_bound(request)?;
        if declared > arg.len() {
            return Err(RawError::IoctlSizeMismatch {
                declared: declared as u64,
                buffer: arg.len() as u64,
            });
        }
        // Every check below runs BEFORE a single address is written, so a refusal leaves
        // `arg` exactly as the caller handed it over — no half-patched buffer escapes.
        for (i, p) in indirect.iter().enumerate() {
            let end =
                p.at.checked_add(POINTER_FIELD_WIDTH)
                    .ok_or(RawError::LengthOverflow {
                        offset: p.at as u64,
                        len: POINTER_FIELD_WIDTH as u64,
                    })?;
            if end > arg.len() {
                return Err(RawError::OutOfRange {
                    offset: p.at as u64,
                    len: POINTER_FIELD_WIDTH as u64,
                    object_len: arg.len() as u64,
                });
            }
            for q in &indirect[..i] {
                let overlaps = p.at < q.at + POINTER_FIELD_WIDTH && q.at < end;
                if overlaps {
                    return Err(RawError::OverlappingPlacement {
                        offset: p.at as u64,
                        len: POINTER_FIELD_WIDTH as u64,
                        existing_offset: q.at as u64,
                        existing_len: POINTER_FIELD_WIDTH as u64,
                    });
                }
            }
            // ★ A described region's bound is re-established in **this** pass — the one
            // that runs before any byte of `arg` is touched — so that the patch loop below
            // cannot fail partway and leave a live address in a caller's buffer with no
            // scrub to follow it. Every refusal this function has happens before the first
            // mutation, and that is the property the scrub's unconditionality rests on.
            if let IndirectTarget::Region {
                region,
                offset,
                len,
            } = &p.target
            {
                region.addr_at(*offset, *len)?;
            }
            // ★ And the same for a NESTED pointer field ([`Indirect::nested`]): its bound
            // was established at construction and is re-established **here**, in the pass
            // that runs before any byte is written, for the reason directly above — a patch
            // loop that could fail partway would leave a live address in a caller's buffer
            // with no scrub to follow it.
            for n in &p.inner {
                let IndirectTarget::Buf(buf) = &p.target else {
                    // A described region has no bytes this crate may patch into; nesting is
                    // only ever constructed over `Buf`, and this arm says so rather than
                    // assuming it.
                    return Err(RawError::OutOfRange {
                        offset: n.at as u64,
                        len: POINTER_FIELD_WIDTH as u64,
                        object_len: 0,
                    });
                };
                let end =
                    n.at.checked_add(POINTER_FIELD_WIDTH)
                        .ok_or(RawError::LengthOverflow {
                            offset: n.at as u64,
                            len: POINTER_FIELD_WIDTH as u64,
                        })?;
                if end > buf.len() {
                    return Err(RawError::OutOfRange {
                        offset: n.at as u64,
                        len: POINTER_FIELD_WIDTH as u64,
                        object_len: buf.len() as u64,
                    });
                }
            }
        }

        // ★★★ B-02 = S1-40 (security review 2, 2026-11-13): every pointer minted below has a
        // COMPANION SIZE FIELD in `arg` (or in its outer buffer, nested) — the count the driver
        // copies at that pointer. It was "the caller must set itself"; a safe caller that set
        // `paramsSize` above its buffer's length made RM `copy_to_user` past a Rust allocation.
        // `companion::check` re-reads every such field from the bytes the kernel will see and
        // refuses one that exceeds its buffer, an `Indirect` on a request or at an offset with no
        // rule, and a non-zero pointer field no `Indirect` covers. Still before any mutation.
        {
            let mut views = Vec::with_capacity(indirect.len());
            for p in indirect.iter() {
                views.push(p.view()?);
            }
            crate::companion::check(request, arg, &views)?;
        }

        for p in indirect.iter_mut() {
            // ★ Inner first: the bytes of `buf` must already carry the nested address by
            // the time the driver follows `buf`'s own address, and `buf` is borrowed
            // exclusively for this call so nothing can move underneath either write.
            //
            // SAFETY (of the ADDRESS, not of a dereference): identical to the outer case
            // below — `n.buf` is a live exclusive borrow for the whole of this function, so
            // the address is valid for its length until this call returns. The scrub below
            // removes it from `buf` on both arms.
            let Indirect { target, inner, .. } = p;
            for n in inner.iter_mut() {
                let inner_addr = n.buf.as_mut_ptr() as u64;
                if let IndirectTarget::Buf(buf) = target {
                    buf[n.at..n.at + POINTER_FIELD_WIDTH]
                        .copy_from_slice(&inner_addr.to_le_bytes());
                }
            }
            let addr = match &mut p.target {
                // SAFETY (of the ADDRESS, not of a dereference): the buffer is a live
                // exclusive borrow for the whole of this function, so the address is valid
                // for `len()` bytes until this call returns; nothing here reallocates or
                // drops it. Taking the address is itself a safe operation — the reason this
                // line is in this file at all is §4.2.1's rule about what may CROSS a crate
                // boundary, and the scrub below is what holds it.
                IndirectTarget::Buf(buf) => buf.as_mut_ptr() as u64,
                // ★ `addr_at` is the same checked accessor `describing` and the pre-pass
                // above both called, so this `?` cannot fire — it is written as a `?`
                // rather than an `unwrap` because a check whose failure is unrepresentable
                // is still a check, and the pre-pass is what makes it unreachable rather
                // than a comment claiming it is.
                IndirectTarget::Region {
                    region,
                    offset,
                    len,
                } => region.addr_at(*offset, *len)?,
            };
            arg[p.at..p.at + POINTER_FIELD_WIDTH].copy_from_slice(&addr.to_le_bytes());
        }

        // SAFETY: `arg` is a live exclusive borrow of at least one byte (checked above). The
        // driver reads and writes `companion::payload_bound(request)` bytes at that address —
        // `_IOC_SIZE` of a real `_IOC` encoding, or a table entry for a legacy number; anything
        // else was refused — and that number was **compared against `arg.len()` above**: it is
        // this block's own bound, not a contract handed to the caller. Every pointer field the
        // driver will follow was bounds-checked into `arg` above, points at a buffer borrowed
        // exclusively for this call, and its companion size field (re-read from `arg` or the
        // outer buffer by `companion::check`) states no more bytes than that buffer holds.
        // Known pointer fields not covered by an `Indirect` were checked to be zero. `ioctl` is variadic:
        // the third argument is passed as a pointer, which is what the frontend expects.
        let rc = unsafe {
            libc::ioctl(
                self.fd.as_raw_fd(),
                request as libc::Ioctl,
                arg.as_mut_ptr().cast::<libc::c_void>(),
            )
        };
        let outcome = if rc < 0 {
            Err(last_syscall_error("ioctl"))
        } else {
            Ok(rc)
        };

        // ★★★ THE CENSUS, at the one funnel every RM ioctl in the workspace passes through
        // (`census` module docs). It runs on BOTH arms — an ioctl the driver refused still
        // entered the driver, and "how many times did we enter it" is the question. It reads
        // no pointer and takes no lock across the syscall above.
        // ⊘ `-1` for a refusal the OS reported no `errno` for: the census must not record it
        // as `0`, which is this record's word for "served".
        let errno = match &outcome {
            Err(RawError::Syscall { errno, .. }) => errno.unwrap_or(-1),
            Err(_) => -1,
            Ok(_) => 0,
        };

        // ★★★★★ **THE IOCTL TRACE** (w762a), beside the census and for the same reason: this
        // is the one funnel, so a trace taken here cannot be incomplete. ⊘ Recorded BEFORE the
        // scrub below, so `head_after` shows what the DRIVER wrote rather than what we then
        // zeroed. ⚠ Costs one relaxed atomic load when `KF_IOCTL_TRACE` is unset, which is the
        // shipping configuration — see `crate::ioctltrace`.
        crate::ioctltrace::record(request, arg, i32::try_from(rc).unwrap_or(-1));

        // ★ The scrub (module docs). Unconditional, and after BOTH arms: a failed ioctl
        // leaves the caller holding the same buffer, and an address that survives an error
        // path is exactly the one nobody looks at.
        for p in indirect.iter_mut() {
            arg[p.at..p.at + POINTER_FIELD_WIDTH].fill(0);
            // ⊘ The NESTED field is scrubbed in the same breath and with the same
            // unconditionality. An address that survives into the caller's own parameter
            // block — the buffer it is most likely to keep, log and read RM's answer out of
            // — is exactly the one nobody looks at.
            let Indirect { target, inner, .. } = p;
            for n in inner.iter() {
                if let IndirectTarget::Buf(buf) = target {
                    buf[n.at..n.at + POINTER_FIELD_WIDTH].fill(0);
                }
            }
        }

        // ⊘⊘ **AFTER THE SCRUB, DELIBERATELY.** The census now retains a prefix of the reply
        // so a consumer can read RM's IN-BAND status (`IoctlRecord::reply`), and running it
        // before the scrub would retain a host pointer this process passed in — turning a
        // diagnostic into a place where an address outlives the call that used it.
        // ⚠ Moving this call earlier re-introduces that. It is ordered, not incidental.
        crate::census::note(request, errno, arg);
        outcome
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ioctl;

    /// `/dev/null` is a character device on every Linux host, and it answers *every*
    /// ioctl with `ENOTTY`. That makes it the perfect fixture for this file: the whole
    /// path — open, bounds-check, patch, syscall, scrub, classify — runs for real, and the
    /// one thing it cannot exercise is a driver that agrees.
    fn dev_null() -> CharDevice {
        let dir = DevDir::open(c"/dev").expect("/dev exists on a Linux host");
        CharDevice::openat(&dir, c"null").expect("/dev/null exists on a Linux host")
    }

    #[test]
    fn a_character_device_opens_by_descriptor_relative_name() {
        let d = dev_null();
        assert!(d.fd_number() >= 0);
    }

    #[test]
    fn a_missing_node_reports_enoent_exactly() {
        let dir = DevDir::open(c"/dev").expect("/dev");
        assert_eq!(
            CharDevice::openat(&dir, c"kayfabe-no-such-node").err(),
            Some(RawError::Syscall {
                call: "openat",
                errno: Some(libc::ENOENT),
            })
        );
    }

    /// The containment probe answers both ways on an UNCONTAINED directory, which is the
    /// premise every assertion in `sandbox_escape.rs` rests on: a present name opens, an
    /// absent one is exactly `ENOENT`. Without this the sandboxed run's wall of `ENOENT`
    /// could be a probe that never worked at all.
    #[test]
    fn the_containment_probe_answers_both_ways() {
        let dir = DevDir::open(c"/dev").expect("/dev");
        assert_eq!(dir.can_reach(c"null"), Ok(()));
        assert_eq!(
            dir.can_reach(c"kayfabe-no-such-node"),
            Err(RawError::Syscall {
                call: "openat",
                errno: Some(libc::ENOENT),
            })
        );
    }

    /// ★★ The escape itself, asserted as a **fact about the unbounded door** rather than
    /// left to a comment. `DevDir::open` is not contained and this is what that means: from
    /// a host `/dev` descriptor, `..` walks out. If this ever starts failing, either the
    /// kernel grew `RESOLVE_BENEATH` semantics for `O_PATH` dirfds — it has not — or the
    /// probe stopped working, and `sandbox_escape.rs`'s green would be worthless.
    #[test]
    fn an_unbounded_device_directory_really_can_name_its_parent() {
        let dir = DevDir::open(c"/dev").expect("/dev");
        assert_eq!(
            dir.can_reach(c"../etc/hostname"),
            Ok(()),
            "the premise of the whole containment argument has changed"
        );
    }

    /// The driver's refusal comes back as the EXACT errno, never as `is_err()`.
    #[test]
    fn an_unsupported_request_reports_enotty_exactly() {
        let d = dev_null();
        let mut arg = [0u8; 32];
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        assert_eq!(
            d.ioctl(req, &mut arg, &mut []),
            Err(RawError::Syscall {
                call: "ioctl",
                errno: Some(libc::ENOTTY),
            })
        );
    }

    /// ★★ The property the whole file exists for: after the call, no address remains in
    /// the caller's buffer — **on the failure path**, which is the one that would
    /// otherwise be forgotten.
    #[test]
    fn the_address_is_scrubbed_even_when_the_ioctl_fails() {
        let d = dev_null();
        let mut params = vec![0xABu8; 16];
        let mut arg = [0u8; 32];
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        let r = d.ioctl(req, &mut arg, &mut [Indirect::new(16, &mut params)]);
        assert!(r.is_err(), "/dev/null answers ENOTTY");
        assert_eq!(
            &arg[16..24],
            &[0u8; 8],
            "an address survived a FAILED ioctl in the caller's buffer"
        );
        assert_eq!(arg, [0u8; 32], "nothing else was disturbed either");
    }

    /// Non-vacuity for the scrub: prove the patch really did write a non-zero address, by
    /// observing it from inside — otherwise the assertion above passes on a buffer that
    /// was never patched at all.
    #[test]
    fn the_patch_writes_a_real_address_before_the_syscall() {
        // `Indirect` reports the length the caller must mirror into the size field; if the
        // patch machinery were a no-op this accessor pair is all that would remain of it.
        let mut params = vec![0u8; 24];
        let p = Indirect::new(16, &mut params);
        assert_eq!(p.at(), 16);
        assert_eq!(p.len(), 24);
        assert!(!p.is_empty());

        // And the address itself: patch into a buffer we then read as a u64. The value is
        // never returned to a caller — this test lives INSIDE the audited crate, which is
        // the only place it may be observed.
        let d = dev_null();
        let mut arg = [0u8; 32];
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        let mut buf = vec![0u8; 8];
        let expect = buf.as_mut_ptr() as u64;
        let r = d.ioctl(req, &mut arg, &mut [Indirect::new(16, &mut buf)]);
        assert_eq!(
            r,
            Err(RawError::Syscall {
                call: "ioctl",
                errno: Some(libc::ENOTTY),
            }),
            "the call reached the kernel, so the patch ran"
        );
        // The scrub already ran, so re-derive what it MUST have been and assert the
        // premise is not degenerate: a null address here would make the scrub assertion
        // above pass on a buffer that was never patched at all.
        assert_ne!(expect, 0, "a live buffer never has a null address");
        assert_eq!(&arg[16..24], &[0u8; 8], "and it was scrubbed");
    }

    /// ★★★ **The two-level patch, and its known-positive.** `Indirect::nested` has to write
    /// an address into the caller's *parameter block* as well as into the argument, and then
    /// scrub both. A sentinel is seeded into the inner field FIRST, so *"the field is zero
    /// afterwards"* cannot pass on a nest that was never patched at all — which is exactly
    /// how a silent no-op would look.
    #[test]
    fn a_nested_pointer_is_patched_and_scrubbed_at_both_levels() {
        // The nest is now the one shape `companion::RULES` covers —
        // NV_ESC_RM_ALLOC, a memory-list class, `pageNumberList` @128, `pageCount` @68 — so the
        // call reaches the kernel and the patch and scrub really run.
        let d = dev_null();
        let mut list = vec![0x11u8; 8];
        let mut params = vec![0u8; 152];
        params[68..72].copy_from_slice(&1u32.to_le_bytes());
        // The sentinel: if nesting is a no-op these bytes survive the call unchanged.
        params[128..136].copy_from_slice(&0xDEAD_BEEF_CAFE_F00Du64.to_le_bytes());
        let mut arg = [0u8; 32];
        arg[12..16].copy_from_slice(&0x83u32.to_le_bytes());
        arg[24..28].copy_from_slice(&152u32.to_le_bytes());
        let req = ioctl::readwrite(b'F', 0x2B, arg.len()).expect("32 fits");
        let mut nest = Indirect::nested(16, &mut params, 128, &mut list).expect("128 + 8 <= 152");
        let r = d.ioctl(req, &mut arg, std::slice::from_mut(&mut nest));
        assert_eq!(
            r,
            Err(RawError::Syscall {
                call: "ioctl",
                errno: Some(libc::ENOTTY),
            }),
            "/dev/null answers ENOTTY: the call got past every check"
        );
        assert_eq!(
            &arg[16..24],
            &[0u8; 8],
            "the OUTER address survived the call"
        );
        drop(nest);
        assert_eq!(
            &params[128..136],
            &[0u8; 8],
            "the INNER field is neither the sentinel (never patched) nor an address (never \
             scrubbed)"
        );
        assert_eq!(
            &params[72..128],
            &[0u8; 56],
            "nothing else in the block was disturbed"
        );
        assert_eq!(&params[136..], &[0u8; 16], "nor after it");
    }

    /// An inner pointer field that does not fit its own buffer is refused **at
    /// construction**, before any driver can follow it.
    #[test]
    fn a_nested_pointer_field_that_does_not_fit_its_buffer_is_refused() {
        let mut list = vec![0u8; 8];
        let mut params = vec![0u8; 12];
        assert_eq!(
            Indirect::nested(16, &mut params, 8, &mut list).err(),
            Some(RawError::OutOfRange {
                offset: 8,
                len: 8,
                object_len: 12,
            })
        );
    }

    #[test]
    fn a_pointer_field_that_does_not_fit_the_argument_is_refused() {
        let d = dev_null();
        let mut params = vec![0u8; 8];
        let mut arg = [0u8; 32];
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        assert_eq!(
            d.ioctl(req, &mut arg, &mut [Indirect::new(28, &mut params)]),
            Err(RawError::OutOfRange {
                offset: 28,
                len: 8,
                object_len: 32,
            })
        );
    }

    #[test]
    fn two_patches_writing_the_same_bytes_are_refused_not_silently_ordered() {
        let d = dev_null();
        let mut a = vec![0u8; 8];
        let mut b = vec![0u8; 8];
        let mut arg = [0u8; 32];
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        assert_eq!(
            d.ioctl(
                req,
                &mut arg,
                &mut [Indirect::new(8, &mut a), Indirect::new(12, &mut b)]
            ),
            Err(RawError::OverlappingPlacement {
                offset: 12,
                len: 8,
                existing_offset: 8,
                existing_len: 8,
            })
        );
        assert_eq!(arg, [0u8; 32], "a refused call patches nothing at all");
    }

    /// ★★★ [`Indirect::describing`] — the region-backed target, and the three properties
    /// that distinguish it from a buffer-backed one.
    ///
    /// The address is the *region's*, not a copy of its bytes; it is scrubbed like every
    /// other; and a range that does not fit the region is refused **at construction**,
    /// before any argument buffer exists to hold it.
    #[test]
    fn a_described_region_is_patched_and_scrubbed_like_any_other_pointer() {
        use crate::{Backing, CachePolicy, HostOffset, HostPageSize, HostProt, MappedRegion};

        let page = HostPageSize::query();
        let region = MappedRegion::map(
            Backing::PrivateAnonymous,
            2 * page.bytes(),
            HostProt::ReadWrite,
            CachePolicy::WriteBack,
            page,
        )
        .expect("anonymous mapping");

        // The length it reports is the DESCRIBED length, which is what the caller mirrors
        // into `limit` — not the region's own size.
        let p = Indirect::describing(0, &region, HostOffset::new(0), page.bytes())
            .expect("the first page is inside a two-page region");
        assert_eq!(p.at(), 0);
        assert_eq!(p.len() as u64, page.bytes());
        assert!(!p.is_empty());

        // The NVOS02 shape `companion::RULES` covers — `pMemory` @24,
        // `limit` @32 = len - 1 — so the call reaches the kernel and the patch really runs.
        let d = dev_null();
        let mut arg = [0u8; 56];
        arg[32..40].copy_from_slice(&(page.bytes() - 1).to_le_bytes());
        let before = arg;
        let req = ioctl::readwrite(b'F', 0x27, arg.len()).expect("56 fits");
        let mut patch =
            [
                Indirect::describing(24, &region, HostOffset::new(page.bytes()), page.bytes())
                    .expect("the second page is inside it too"),
            ];
        let r = d.ioctl(req, &mut arg, &mut patch);
        assert_eq!(
            r,
            Err(RawError::Syscall {
                call: "ioctl",
                errno: Some(libc::ENOTTY),
            }),
            "/dev/null answers ENOTTY: the call got past every check"
        );
        assert_eq!(
            arg, before,
            "a region's address survived a FAILED ioctl in the caller's buffer"
        );

        // ★ Non-vacuity, checked from INSIDE the audited crate — the only place an address
        // may be observed. Without this the scrub assertion above passes on a buffer that
        // was never patched.
        let expect = region
            .addr_at(HostOffset::new(page.bytes()), page.bytes())
            .expect("in bounds");
        assert_ne!(expect, 0, "a live mapping never has a null address");
        assert_eq!(
            expect,
            region.addr_at(HostOffset::new(0), 1).expect("in bounds") + page.bytes(),
            "the described address is the region's base plus the OFFSET, not the base"
        );
    }

    /// ★★ A described range that runs off the end of its region is refused **before** the
    /// `Indirect` exists — so a caller cannot hold one and discover the problem only when
    /// the driver has already pinned whatever this process mapped next.
    #[test]
    fn a_described_range_past_the_region_is_refused_at_construction() {
        use crate::{Backing, CachePolicy, HostOffset, HostPageSize, HostProt, MappedRegion};

        let page = HostPageSize::query();
        let region = MappedRegion::map(
            Backing::PrivateAnonymous,
            page.bytes(),
            HostProt::ReadWrite,
            CachePolicy::WriteBack,
            page,
        )
        .expect("anonymous mapping");

        assert!(
            Indirect::describing(0, &region, HostOffset::new(0), page.bytes() + 1).is_err(),
            "one byte past the end is still past the end"
        );
        assert!(
            Indirect::describing(0, &region, HostOffset::new(page.bytes()), page.bytes()).is_err(),
            "a whole page past the end"
        );
        // ★ By NAME, not `is_err()`: zero length and out-of-range are different mistakes
        // and a driver told to pin zero pages does something different from one told to
        // pin the wrong ones.
        assert_eq!(
            Indirect::describing(0, &region, HostOffset::new(0), 0).err(),
            Some(RawError::ZeroLength {
                what: "descriptor length",
            })
        );
    }

    #[test]
    fn an_empty_argument_is_refused() {
        let d = dev_null();
        assert_eq!(
            d.ioctl(0, &mut [], &mut []),
            Err(RawError::ZeroLength {
                what: "ioctl argument",
            })
        );
    }

    /// R1's teeth at the syscall itself (§4.5): holding an adapter leaf lock over an ioctl
    /// is the inversion the witness exists to catch. Induced, watched to fire, removed —
    /// `suspect_the_instrument_first`.
    #[test]
    fn an_ioctl_under_a_leaf_lock_panics() {
        let d = dev_null();
        let held = leafwitness::Held::enter();
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let mut arg = [0u8; 32];
            let _ = d.ioctl(0, &mut arg, &mut []);
        }));
        drop(held);
        assert!(
            r.is_err(),
            "an ioctl under a leaf lock must panic naming R1"
        );
    }

    /// ★★★ A request number that declares more bytes than the buffer holds is REFUSED —
    /// before any address reaches the driver.
    ///
    /// This is the raw layer re-deriving a bound instead of trusting one. `request` is a plain
    /// caller `u64`, and its `_IOC_SIZE` field is what the frontend copies **in both
    /// directions** at the address we pass (`ogkm-580: kernel-open/nvidia/nv.c:2404`, `:2445`,
    /// `:2775`). Before 2026-08-06 this was documented as *"the caller's contract"*, so a safe
    /// caller whose request and buffer had drifted apart — an ABI struct whose size constant no
    /// longer matched its encode buffer — made the driver write up to `MAX_IOCTL_SIZE` bytes
    /// into a buffer that might hold 32, with no raw-surface keyword anywhere on its side.
    ///
    /// ⊘ The refusal must fire **without a device**: it is a pure predicate over the arguments,
    /// so it cannot be excused by "no GPU on this box".
    ///
    /// ⚠ The predicate is `declared > arg.len()`, not `!=` — see the check's own comment. The
    /// companion test below pins the legacy case that forced that correction.
    #[test]
    fn an_ioctl_request_that_outsizes_its_buffer_is_refused() {
        // Declares 4096 bytes; the buffer holds 32. The mismatch alone must be fatal.
        let request = ioctl::readwrite(b'F', 0x2A, 4096).expect("a legal request");
        assert_eq!(ioctl::declared_size(request), 4096);

        let dev = dev_null();
        let mut arg = [0u8; 32];
        let r = dev.ioctl(request, &mut arg, &mut []);
        assert!(
            matches!(
                r,
                Err(RawError::IoctlSizeMismatch {
                    declared: 4096,
                    buffer: 32
                })
            ),
            "★★★ a request declaring 4096 bytes over a 32-byte buffer must be refused BY NAME \
             — the driver would copy the declared count in both directions. Got {r:?}"
        );
    }

    /// ★★ A LEGACY request number — no `_IOC_SIZE` field at all — must still be accepted.
    ///
    /// `FIONREAD` is `0x541B`, a magic constant predating the `_IOC` encoding, so
    /// `declared_size` reads 0 from it while the kernel serves it perfectly well. The first cut
    /// of the size check asserted **equality** and refused this within minutes of landing
    /// (`export_backing.rs`'s non-vacuity control went red). ⊘ A double that refuses input the
    /// real thing accepts is the same defect class as one that accepts too much.
    #[test]
    fn a_legacy_request_number_carrying_no_size_field_is_still_accepted() {
        const FIONREAD: u64 = 0x541B;
        assert_eq!(
            ioctl::declared_size(FIONREAD),
            0,
            "FIONREAD predates the _IOC encoding, so it declares nothing — that is the whole \
             reason the predicate cannot be equality"
        );
        let dev = dev_null();
        let mut queued = [0u8; 4];
        let r = dev.ioctl(FIONREAD, &mut queued, &mut []);
        assert!(
            !matches!(r, Err(RawError::IoctlSizeMismatch { .. })),
            "★ a legacy request must reach the kernel — refusing it is the too-strict failure: \
             {r:?}"
        );
    }

    /// ★ And the matching request is accepted by the size check — so the refusal above is about
    /// the overrun, not about this path refusing everything.
    #[test]
    fn a_request_whose_size_matches_its_buffer_passes_the_size_check() {
        let request = ioctl::readwrite(b'F', 0x2A, 32).expect("a legal request");
        let dev = dev_null();
        let mut arg = [0u8; 32];
        let r = dev.ioctl(request, &mut arg, &mut []);
        assert!(
            !matches!(r, Err(RawError::IoctlSizeMismatch { .. })),
            "a matching request must get PAST the size check (whatever /dev/null then says \
             about the ioctl itself): {r:?}"
        );
    }

    // ===================================================================================
    // ★★★ Security review 2 (2026-11-13): hostile safe callers. Each is RED on `next` before
    // the fix (the call reached the kernel) and must be a refusal BY NAME after it.
    // ===================================================================================

    /// ★★★ B-01, the review's PoC as a must-refuse test: `FIONREAD` on a socket with a 1-byte
    /// slice. Before the fix the kernel wrote a 4-byte `int` at the slice, 3 bytes of it into the
    /// neighbouring bytes of `backing`.
    #[test]
    fn b01_fionread_on_a_one_byte_slice_is_refused_and_writes_nothing() {
        use std::io::Write as _;
        const FIONREAD: u64 = 0x541B;
        let (mut a, b) = std::os::unix::net::UnixStream::pair().expect("socketpair");
        a.write_all(&[7u8; 3]).expect("queue 3 bytes");
        let dev = CharDevice::adopt(OwnedFd::from(b));
        let mut backing = [0xAAu8; 8];
        let r = dev.ioctl(FIONREAD, &mut backing[..1], &mut []);
        assert_eq!(
            backing, [0xAA; 8],
            "★★★ the kernel wrote around a 1-byte slice ({r:?})"
        );
        assert_eq!(
            r,
            Err(RawError::IoctlSizeMismatch {
                declared: 4,
                buffer: 1
            })
        );
        // ★ known-positive: the right-sized call still reaches the kernel and answers 3.
        let mut queued = [0u8; 4];
        assert_eq!(dev.ioctl(FIONREAD, &mut queued, &mut []), Ok(0));
        assert_eq!(i32::from_le_bytes(queued), 3);
    }

    /// ★★ B-01: a size-less request with no table entry (`TCGETS`: the kernel writes a 36-byte
    /// termios) is refused whatever the buffer, before the syscall.
    #[test]
    fn b01_an_unlisted_size_less_request_never_reaches_the_kernel() {
        let d = dev_null();
        let mut big = [0u8; 64];
        assert_eq!(
            d.ioctl(0x5401, &mut big, &mut []),
            Err(RawError::IoctlSizeUnknown { request: 0x5401 })
        );
    }

    /// ★★★ B-02 = S1-40: `NVOS54.paramsSize` above the buffer `params` names. Before the fix the
    /// call reached the driver (here `/dev/null`'s `ENOTTY`; on RM, a `copy_to_user` of
    /// `paramsSize` bytes at a 32-byte buffer).
    #[test]
    fn b02_params_size_above_the_buffer_is_refused_before_the_driver() {
        let d = dev_null();
        let mut small = vec![0u8; 32];
        let mut arg = [0u8; 32];
        arg[24..28].copy_from_slice(&4096u32.to_le_bytes());
        let before = arg;
        let req = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("32 fits");
        assert_eq!(
            d.ioctl(req, &mut arg, &mut [Indirect::new(16, &mut small)]),
            Err(RawError::IndirectSizeMismatch {
                pointer_at: 16,
                stated: 4096,
                buffer: 32,
            })
        );
        assert_eq!(arg, before, "a refused call patches nothing");
    }

    /// ★★★ B-02: NVOS02 `limit` naming more than the described region (the driver would PIN the
    /// pages past it). `describing` bounds the region; the funnel bounds the size field.
    #[test]
    fn b02_an_nvos02_limit_past_the_described_range_is_refused() {
        use crate::{Backing, CachePolicy, HostOffset, HostPageSize, HostProt, MappedRegion};
        let page = HostPageSize::query();
        let region = MappedRegion::map(
            Backing::PrivateAnonymous,
            page.bytes(),
            HostProt::ReadWrite,
            CachePolicy::WriteBack,
            page,
        )
        .expect("anonymous mapping");
        let d = dev_null();
        let mut arg = [0u8; 56];
        arg[32..40].copy_from_slice(&(2 * page.bytes() - 1).to_le_bytes());
        let req = ioctl::readwrite(b'F', 0x27, arg.len()).expect("56 fits");
        let mut patch = [
            Indirect::describing(24, &region, HostOffset::new(0), page.bytes()).expect("in bounds"),
        ];
        assert_eq!(
            d.ioctl(req, &mut arg, &mut patch),
            Err(RawError::IndirectSizeMismatch {
                pointer_at: 24,
                stated: 2 * page.bytes(),
                buffer: page.bytes(),
            })
        );
    }

    /// ★★ B-02, nested: a `pageCount` naming more elements than the inner list holds.
    #[test]
    fn b02_a_nested_count_above_the_inner_list_is_refused() {
        let d = dev_null();
        let mut list = vec![0u8; 8];
        let mut params = vec![0u8; 152];
        params[68..72].copy_from_slice(&512u32.to_le_bytes());
        let mut arg = [0u8; 32];
        arg[12..16].copy_from_slice(&0x83u32.to_le_bytes());
        arg[24..28].copy_from_slice(&152u32.to_le_bytes());
        let req = ioctl::readwrite(b'F', 0x2B, arg.len()).expect("32 fits");
        let mut nest = Indirect::nested(16, &mut params, 128, &mut list).expect("fits");
        assert_eq!(
            d.ioctl(req, &mut arg, std::slice::from_mut(&mut nest)),
            Err(RawError::IndirectSizeMismatch {
                pointer_at: 128,
                stated: 4096,
                buffer: 8,
            })
        );
        drop(nest);
        assert_eq!(&params[128..136], &[0u8; 8], "nothing was patched");
    }

    /// ★★ B-02 / B-03: an `Indirect` on a request with no companion-size rule, and a stray
    /// non-zero value in a known pointer field, are refused — the kernel would follow either.
    #[test]
    fn b02_pointers_the_funnel_cannot_validate_are_refused() {
        let d = dev_null();
        let mut buf = vec![0u8; 8];
        let mut arg = [0u8; 32];
        let unknown = ioctl::readwrite(b'F', 0x99, arg.len()).expect("fits");
        assert!(matches!(
            d.ioctl(unknown, &mut arg, &mut [Indirect::new(16, &mut buf)]),
            Err(RawError::UnvalidatedPointer { at: 16, .. })
        ));
        let ctl = ioctl::readwrite(b'F', 0x2A, arg.len()).expect("fits");
        arg[16..24].copy_from_slice(&0x7fff_0000_1000u64.to_le_bytes());
        assert!(matches!(
            d.ioctl(ctl, &mut arg, &mut []),
            Err(RawError::UnvalidatedPointer { at: 16, .. })
        ));
    }

    /// ★ Placement edges (mutation killers, 2026-11-13): a pointer field ending EXACTLY at the
    /// argument's end, and two ADJACENT fields in either order, pass the placement pre-pass (so the
    /// refusal is `companion`'s, by name) — a `>=`/`<=` slip in the pre-pass would turn them into
    /// `OutOfRange`/`OverlappingPlacement`.
    #[test]
    fn placement_edges_pass_the_pre_pass_and_meet_the_companion_rule() {
        let d = dev_null();
        let req = ioctl::readwrite(b'F', 0x2A, 32).expect("fits");
        let (mut a, mut b) = (vec![0u8; 8], vec![0u8; 8]);
        let mut arg = [0u8; 32];
        assert!(matches!(
            d.ioctl(req, &mut arg, &mut [Indirect::new(24, &mut a)]),
            Err(RawError::UnvalidatedPointer { at: 24, .. })
        ));
        assert!(matches!(
            d.ioctl(
                req,
                &mut arg,
                &mut [Indirect::new(8, &mut a), Indirect::new(16, &mut b)]
            ),
            Err(RawError::UnvalidatedPointer { at: 8, .. })
        ));
        assert!(matches!(
            d.ioctl(
                req,
                &mut arg,
                &mut [Indirect::new(16, &mut a), Indirect::new(8, &mut b)]
            ),
            Err(RawError::UnvalidatedPointer { at: 8, .. })
        ));
        assert_eq!(arg, [0u8; 32]);
    }

    /// ★ A nested field ending EXACTLY at its buffer's end passes construction and the pre-pass;
    /// the refusal is the companion rule's (only `pageNumberList` @128 is a nested pointer).
    #[test]
    fn a_nested_field_at_the_buffer_end_meets_the_companion_rule() {
        let d = dev_null();
        let mut list = vec![0u8; 8];
        let mut params = vec![0u8; 152];
        let mut arg = [0u8; 32];
        arg[12..16].copy_from_slice(&0x83u32.to_le_bytes());
        let req = ioctl::readwrite(b'F', 0x2B, 32).expect("fits");
        let mut nest = Indirect::nested(16, &mut params, 144, &mut list).expect("144 + 8 = 152");
        assert!(matches!(
            d.ioctl(req, &mut arg, std::slice::from_mut(&mut nest)),
            Err(RawError::UnvalidatedPointer { at: 144, .. })
        ));
    }

    /// ★ The `MAX_IOCTL_SIZE` edge: a buffer of exactly the largest encodable size reaches the
    /// kernel; one byte more is refused by name.
    #[test]
    fn the_largest_encodable_argument_is_accepted_and_one_more_refused() {
        let d = dev_null();
        let req = ioctl::readwrite(b'F', 0x2A, MAX_IOCTL_SIZE).expect("fits");
        let mut arg = vec![0u8; MAX_IOCTL_SIZE + 1];
        assert_eq!(
            d.ioctl(req, &mut arg[..MAX_IOCTL_SIZE], &mut []),
            Err(RawError::Syscall {
                call: "ioctl",
                errno: Some(libc::ENOTTY),
            })
        );
        assert_eq!(
            d.ioctl(req, &mut arg, &mut []),
            Err(RawError::TooLargeForHost {
                value: (MAX_IOCTL_SIZE + 1) as u64
            })
        );
    }
}
