# Guest kernel patches

One patch file per kernel change, K-A to K-J. There is no K-F patch: that change is the measured
kernel command-line token `efi=noruntime`. Both lines carry the same set, byte for byte:
`guest-tools/kernel/patches/7.0.0-30.30/` (`linux` `7.0.0-30.30`, the 26.04 CPU line) and
`guest-tools/kernel/patches/7.0.0-28.28-hwe/` (`linux-hwe-7.0` `7.0.0-28.28~24.04.1`, the GPU line).
Every touched file is byte-identical in the two Ubuntu source trees, and no Ubuntu delta touches a
patched function.

`guest-tools/kernel/build-reproducible.py` applies the set in file-name order, inside the line's build
container, with the exact-context applier (no fuzz, no offset; each patch only touches its named
paths, `KERNEL_PATCHES`), before `olddefconfig`. Each patch's digest is in its line's kernel build lock
(`guest-tools/build-inputs/kernel-7.0.0-30.30.json`, `kernel-hwe-7.0.0-28.28.json`). Every hunk
applies exactly to both Ubuntu source trees. Two builders build each line's bzImage, and both must
equal the lock's `expected_sha256`.

| file | change | files and functions |
|---|---|---|
| `0001-k-a-tdx-user-cpuid-answers-zeros.patch` | K-A: a user-mode CPUID answers zeros on TDX, no `__tdx_hypercall` | `arch/x86/coco/tdx/tdx.c` `virt_exception_user` |
| `0002-k-b-snp-user-vmmcall-answers-eperm.patch` | K-B: a user-mode VMMCALL answers `-KVM_EPERM` on SEV-SNP, no GHCB call | `arch/x86/coco/sev/vc-handle.c` `vc_handle_vmmcall` |
| `0003-k-c-snp-user-cpuid-from-an-online-time-cache.patch` | K-C: a user-mode CPUID takes the hypervisor-supplied fields and leaf 0xD subleaf 1 from a per-CPU cache filled when the CPU comes online | `arch/x86/coco/sev/vc-handle.c` (before `#include "vc-shared.c"`), `arch/x86/coco/sev/vc-shared.c` `vc_handle_cpuid_snp` |
| `0004-k-d-kvmclock-off-under-a-trusted-tsc.patch` | K-D: no kvm-clock on TDX or with Secure TSC | `arch/x86/kernel/kvmclock.c` `kvmclock_init` |
| `0005-k-e-snp-user-rdtsc-intercept-refused.patch` | K-E: an intercepted user-mode RDTSC/RDTSCP is refused (SIGBUS) | `arch/x86/coco/sev/vc-shared.c` `vc_handle_rdtsc` |
| `0006-k-g-kvm-no-shared-per-cpu-pages-in-a-confidential-guest.patch` | K-G: no steal time (nor its readers), async page faults or PV EOI in a confidential guest | `arch/x86/kernel/kvm.c` `kvm_guest_cpu_init`, `kvm_guest_init` |
| `0007-k-h-aml-system-memory-never-maps-usable-ram.patch` | K-H: AML SystemMemory never maps E820 usable RAM in a confidential guest | `drivers/acpi/acpica/exregion.c` `acpi_ex_system_memory_space_handler` (+ its includes, under `CONFIG_X86`) |
| `0008-k-i-a-confidential-guest-adopts-kvm-or-no-hypervisor-identity.patch` | K-I: a confidential guest adopts KVM's identity or none | `arch/x86/kernel/cpu/hypervisor.c` `detect_hypervisor_vendor` (+ `#include <linux/cc_platform.h>`) |
| `0009-k-j-no-forced-hpet-or-host-chosen-rcba.patch` | K-J: no forced HPET, no host-chosen RCBA in a confidential guest | `arch/x86/kernel/hpet.c` `hpet_late_init`, `arch/x86/kernel/quirks.c` `ich_force_enable_hpet`, `drivers/pci/quirks.c` `asus_hides_smbus_lpc_ich6_suspend` (+ one `#include <linux/cc_platform.h>` each) |

## The bounded search for hypervisor-signature readers

Searched in both Ubuntu source trees (`linux` `7.0.0-30.30` and `linux-hwe-7.0` `7.0.0-28.28~24.04.1`,
unpacked with `dpkg-source -x`; `tools/` excluded): every
`cpuid_base_hypervisor(` call and every caller of a `*_cpuid_base()` helper. The two trees give the same
nine `cpuid_base_hypervisor(` lines and the same 24 helper references, in byte-identical files. A caller
that selects a clock, a shared page or an MSR-backed interface outside KVM's would need K-I's
condition too; **none is**, so K-I touches `arch/x86/kernel/cpu/hypervisor.c` only.

| caller (file:line) | function | why it is not gated |
|---|---|---|
| `arch/x86/include/asm/cpuid/api.h:194` | `cpuid_base_hypervisor` | the helper itself |
| `arch/x86/kernel/kvm.c:898` (`:908`, `:915`, `:921`, `:926`, `:932`) | `__kvm_cpuid_base`, `kvm_cpuid_base`, `kvm_para_available`, `kvm_arch_para_features`, `kvm_arch_para_hints`, `kvm_detect` | KVM's own identity: the one K-I keeps |
| `arch/x86/kernel/cpu/bhyve.c:32` | `bhyve_detect` | a `hypervisors[]` detect(): skipped by K-I |
| `arch/x86/include/asm/acrn.h:28`, `arch/x86/kernel/cpu/acrn.c:24` | `acrn_cpuid_base`, `acrn_detect` | a `hypervisors[]` detect(): skipped by K-I |
| `arch/x86/kernel/jailhouse.c:52`, `:57` | `jailhouse_cpuid_base`, `jailhouse_detect` | a `hypervisors[]` detect(): skipped by K-I |
| `arch/x86/xen/enlighten_hvm.c:290` | `xen_platform_hvm` | a `hypervisors[]` detect(): skipped by K-I |
| `arch/x86/xen/enlighten_pv.c:1612` | `xen_platform_pv` | a `hypervisors[]` detect() (Xen PV only): skipped by K-I |
| `arch/x86/include/asm/xen/hypervisor.h:46` | `xen_cpuid_base` | the Xen helper |
| `arch/x86/xen/enlighten_hvm.c:97`, `:262` | `init_hvm_pv_info`, `msi_ext_dest_id` | Xen HVM platform hooks: run only after Xen's identity is adopted |
| `arch/x86/xen/time.c:506` | `xen_tsc_safe_clocksource` | Xen's time init: only on an adopted Xen platform |
| `arch/x86/pci/xen.c:523` | `xen_hvm_msi_init` | Xen HVM PCI init: only on an adopted Xen platform |
| `drivers/xen/events/events_base.c:2208` | `xen_init_setup_upcall_vector` | Xen event channels: only on an adopted Xen platform |
| `drivers/xen/grant-table.c:1531` | `gnttab_need_v2` | under `xen_pv_domain()`: Xen PV only |
| `arch/x86/platform/pvh/enlighten.c:119` | `xen_prepare_pvh` | the Xen PVH boot entry only (these guests boot the bzImage through the EFI stub) |
| `arch/x86/kernel/jailhouse.c:278` | `jailhouse_paravirt` | kernel-mode configuration: PCI probing (`arch/x86/pci/legacy.c:39` stride, `include/linux/hypervisor.h:43` isolated PCI functions); no clock, shared page or MSR |
| `arch/x86/xen/enlighten_hvm.c:242` | `xen_parse_nopv` | kernel-mode configuration: the `xen_nopv` command-line parameter (sets `nopv`); not on the measured command lines |
| `drivers/tty/hvc/hvc_xen.c:698` | `xen_hvm_early_write` | kernel-mode configuration: `earlyprintk=xen`'s port-0xE9 writes; not on the measured command lines |
| `arch/x86/kvm/cpuid.c:214` | `kvm_get_hypervisor_cpuid` | KVM host code, not guest code |

KVM's `kvm_para_available()` callers (KVM's identity, kept by K-I): `arch/x86/kernel/kvm.c:700`,
`arch/x86/kernel/kvmclock.c:244`, `:293` (kvm-clock: K-D), `drivers/cpuidle/cpuidle-haltpoll.c:110`,
`drivers/cpuidle/governors/haltpoll.c:149` (idle polling: kernel-mode configuration), `drivers/ptp/ptp_kvm_x86.c:28`
(the KVM PTP clock driver, KVM's own interface).
