# How sdbootupd works

ostree keeps writing [Boot Loader Specification](https://uapi-group.org/specifications/specs/boot_loader_specification/)
(BLS) entries to `/boot/loader/entries`, one for each deployment. Each entry
points to a kernel and an initrd in `/boot/ostree/`. sdbootupd turns each
entry into a signed Unified Kernel Image (UKI) on the EFI system partition
(ESP):

1. **On shutdown or reboot**, `sdbootupd-update.service` runs
   `sdbootupctl update`. It is ordered so that it runs *after*
   `ostree-finalize-staged.service` has written the BLS entry for a newly
   staged deployment.
2. For each BLS entry, `ukify` builds a UKI from the kernel, the initrd, the
   kernel command line and the deployment's `os-release`. The result is signed
   with the secure boot key and with a PCR 11 policy. If ukify supports it
   (systemd 262 and later), the UKI also carries PCR 11 policies that can
   only be satisfied from the initrd (`SignInitrdPCRs=`).
   `rd.shell=0` is added to the command line, so a failed boot halts instead
   of opening the initrd's emergency shell, which would give anyone at the
   console root access to the already unlocked root filesystem.
   Builds are cached by UKI configuration and `sdbootupd` version in
   `/var/lib/sdbootupd/ukis/`.
3. The UKIs are synced to `/boot/efi/EFI/Linux/<entry>.efi`. systemd-boot
   discovers them there automatically. Stale UKIs are removed from the ESP.
4. The upstream `systemd-bootx64.efi` is signed and copied to
   `EFI/systemd/` and to the fallback path `EFI/BOOT/BOOTX64.EFI`.
   On the first run, `bootctl install` also creates the boot entry and
   prepares Secure Boot key enrollment (see [Secure Boot](installation.md#secure-boot)).
5. **After boot**, `sdbootupd-cleanup.service` deletes cached UKI builds
   that are no longer used.

On its first run, sdbootupd sets the ostree option `sysroot.bootloader=none`.
From then on, ostree no longer touches GRUB. Rollback still works: every deployment
ostree keeps has its own UKI, and you can pick it in the systemd-boot menu.

The firmware and systemd-boot only ever read the ESP. `/boot` is read only
by the running system when it builds UKIs. That's why `/boot` can be
encrypted, and it must be, because sdbootupd signs whatever it finds there
(see [Encrypted /boot](installation.md#encrypted-boot)).

## Files

| Path | Purpose |
|---|---|
| `/usr/libexec/sdbootupd` | The program, run by the systemd units |
| `/usr/bin/sdbootupctl` | Symlink to `/usr/libexec/sdbootupd`, for running it by hand |
| `/etc/sdbootupd.conf` | Optional configuration (see [Configuration](../README.md#configuration)) |
| `/var/lib/sdbootupd/keys/` | Secure Boot key/cert, PCR signing key and the optional LUKS keyfile (root only) |
| `/var/lib/sdbootupd/ukis/` | Cache of built UKIs |
| `/var/lib/sdbootupd/stage` | Set of UKIs that should currently be on the ESP |
| `/boot/loader/entries/` | BLS entries written by ostree (input) |
| `/boot/efi/EFI/Linux/` | UKIs on the ESP (output) |

The keys are not owned by the package, and uninstalling it leaves them in
place. **Back up `/var/lib/sdbootupd/keys/`.** Without the Secure Boot key
you cannot sign new boot images for firmware that only trusts that key.

## Systemd units

| Unit | Enabled by default | Purpose |
|---|---|---|
| `sdbootupd-update.service` | yes | Runs `sdbootupctl update` on shutdown |
| `sdbootupd-cleanup.service` | yes | Runs `sdbootupctl cleanup` after boot |
| `sdbootupd-tpm2-autoenroll.service` | no | Re-enrolls the TPM2 after every boot (see [Automatic re-enrollment](installation.md#automatic-re-enrollment)) |
