# sdbootupd

sdbootupd replaces [bootupd](https://github.com/coreos/bootupd) on
[Fedora Atomic Desktops](https://fedoraproject.org/atomic-desktops/)
(Silverblue, Kinoite, …). It swaps the default shim + GRUB boot chain for
**systemd-boot** with **Unified Kernel Images (UKIs)** that are signed with
**your own Secure Boot key**. That makes **TPM2-based full disk encryption**
practical: the LUKS key is sealed to a signed PCR policy, so it survives
kernel and initrd updates without re-enrolling.

> [!WARNING]
> This is a personal project that changes how your machine boots. Keep your
> LUKS passphrase and a bootable recovery medium at hand, and read the
> [Secure Boot](#secure-boot-setup) section before enrolling keys.

## How it works

ostree keeps writing [Boot Loader Specification](https://uapi-group.org/specifications/specs/boot_loader_specification/)
entries to `/boot/loader/entries`, one for each deployment. sdbootupd turns
each entry into a signed UKI:

1. **On shutdown or reboot**, `sdbootupd-update.service` runs
   `sdbootupd update`. It is ordered so that it runs *after*
   `ostree-finalize-staged.service` has written the BLS entry for a newly
   staged deployment.
2. For each BLS entry, `ukify` builds a UKI from the kernel, the initrd, the
   kernel command line and the deployment's `os-release`. It then:
   - signs the UKI and the kernel with the Secure Boot key,
   - if TPM2 is enabled, embeds signed PCR 11 policies made with the PCR
     key.

   Builds are cached in `/var/lib/sdbootupd/ukis/`, keyed by the entry's
   content, the configuration and the sdbootupd version.
3. The UKIs are synced to `/boot/efi/EFI/Linux/<entry>.efi`. systemd-boot
   discovers them there automatically. Stale UKIs are removed from the ESP.
4. The upstream `systemd-bootx64.efi` is signed and copied to
   `EFI/systemd/` and to the fallback path `EFI/BOOT/BOOTX64.EFI`.
   On the first run, `bootctl install` also creates the boot entry and
   prepares Secure Boot key enrollment.
5. **After boot**, `sdbootupd-cleanup.service` deletes cached UKI builds
   that are no longer used.

On its first run, sdbootupd sets the ostree option
`sysroot.bootloader=none`. From then on, ostree no longer touches GRUB.
Rollback still works: every deployment ostree keeps has its own UKI, and you
can pick it in the systemd-boot menu.

### Files

| Path | Purpose |
|---|---|
| `/etc/sdbootupd.conf` | Optional configuration (see [`sdbootupd.conf.example`](sdbootupd.conf.example)) |
| `/var/lib/sdbootupd/keys/` | Secure Boot key/cert, PCR signing key and the optional LUKS keyfile (root only) |
| `/var/lib/sdbootupd/ukis/` | Cache of built UKIs |
| `/var/lib/sdbootupd/stage` | Set of UKIs that should currently be on the ESP |
| `/boot/efi/EFI/Linux/` | UKIs on the ESP |

The keys are not owned by the package, and uninstalling it leaves them in
place. **Back up `/var/lib/sdbootupd/keys/`.** Without the Secure Boot key
you cannot sign new boot images for firmware that only trusts that key.

## Requirements

- Fedora Atomic Desktop on x86_64 with UEFI.
- `/boot` and the ESP mounted at `/boot/efi` (the Fedora Atomic default
  layout).
- For TPM2 unlock: a TPM 2.0 chip and LUKS2-encrypted volumes.

## Installation

Build the RPM (or download one from the releases):

```sh
make VERSION=0.2.0 rpm
```

bootupd is part of the base image, so remove it and layer sdbootupd in its
place:

```sh
sudo rpm-ostree override remove bootupd --install ./x86_64/sdbootupd-0.2.0-1.*.x86_64.rpm
```

If you build your own image, install the package in the Containerfile
instead.

After rebooting into the new deployment, run the first update by hand:

```sh
sudo sdbootupd update
sudo sdbootupd status
```

This generates the keys, builds the UKIs and installs systemd-boot. From then
on, updates happen automatically on every shutdown.

## Secure Boot setup

The firmware has to trust your own key. `bootctl install` puts enrollment
files for your key (PK, KEK and db) into `loader/keys/auto/` on the ESP.

1. Reboot into the firmware setup and put Secure Boot into **Setup Mode**
   (often called "Clear Secure Boot keys" or "Reset to Setup Mode").
2. Boot systemd-boot. Depending on `secure-boot-enroll` in
   `/boot/efi/loader/loader.conf`, it either enrolls the keys automatically
   or offers an *Enroll Secure Boot keys* menu entry.
3. Turn Secure Boot back on if the firmware didn't do it already, then check
   the result with `bootctl status`.

> [!CAUTION]
> Once enrolled, the firmware trusts **only your key**. Firmware drivers
> (option ROMs) of GPUs or NICs signed with Microsoft's UEFI CA will no
> longer load. On some machines that means no display before the OS boots,
> or a machine that won't boot at all. Windows and other distributions won't
> boot with Secure Boot on either. Check your hardware before enrolling, and
> make sure you know how to reset the Secure Boot keys in your firmware.

## TPM2 disk unlock

With TPM2 enabled, each UKI carries PCR 11 policies signed with your PCR
key. The LUKS volumes are enrolled with a TPM2 policy that requires:

- **PCR 7** to have its current value: Secure Boot is on and only your keys
  are enrolled.
- **PCR 11** to match a policy signed with your PCR key: one of *your* UKIs
  booted, and the boot is still in the `enter-initrd` phase.

Kernel updates don't change the enrollment, because each new UKI carries a
fresh signed policy. Once the system leaves the initrd, PCR 11 changes and
the key can no longer be unsealed. Even code on the root filesystem can't
get at it.

### Setup

1. Make sure the initrd can unlock volumes with the TPM2. It needs TPM2
   support (the dracut `tpm2-tss` module), and the volumes have to be
   opened with `tpm2-device=auto`, for example:

   ```sh
   sudo rpm-ostree kargs --append-if-missing=rd.luks.options=tpm2-device=auto
   ```

2. Enable TPM2 in `/etc/sdbootupd.conf` and list the LUKS devices:

   ```ini
   [TPM2]
   Enabled=yes
   Disks=/dev/disk/by-uuid/<luks-uuid>
   ```

3. Rebuild the UKIs with the signed PCR policies, then reboot so the new
   UKI is the one that's measured:

   ```sh
   sudo sdbootupd update
   systemctl reboot
   ```

4. Enroll the TPM2. It asks for the LUKS passphrase of each disk:

   ```sh
   sudo sdbootupd enroll-tpm2
   ```

On the next boot the disks unlock without a passphrase. If the TPM2 refuses
to unseal (for example after Secure Boot changes), the normal passphrase
prompt appears.

### Automatic re-enrollment

A firmware update or a dbx (Secure Boot revocation list) update changes
PCR 7. After that, the TPM2 enrollment no longer matches, and you have to
type the passphrase and run `enroll-tpm2` again. To do this automatically:

```sh
sudo sdbootupd enable-tpm2-autoenroll
```

This adds a random keyfile (`/var/lib/sdbootupd/keys/luks.key`) to every
configured disk. It also enables `sdbootupd-tpm2-autoenroll.service`, which
enrolls the TPM2 again with that keyfile after every boot.

> [!NOTE]
> Anyone with root access can use the keyfile to unlock the disks, now and
> later. `sudo sdbootupd disable-tpm2-autoenroll` disables the service and
> offers to remove the keyfile from the disks.

### Configuration

All options are optional. [`sdbootupd.conf.example`](sdbootupd.conf.example)
documents them with their defaults:

| Section | Option | Default | Meaning |
|---|---|---|---|
| `[UKI]` | `Microcode` | — | Microcode initrd to prepend to the UKI |
| `[UKI]` | `Splash` | — | Boot splash image (BMP) |
| `[UKI]` | `PCRBanks` | `sha256` | PCR banks to sign policies for |
| `[TPM2]` | `Enabled` | `no` | Embed signed PCR policies and allow enrollment |
| `[TPM2]` | `Disks` | — | LUKS devices to enroll (space or comma separated) |
| `[TPM2]` | `PCRs` | `7` | PCRs bound by value (`--tpm2-pcrs`) |
| `[TPM2]` | `PCRsSigned` | `11` | PCRs bound by signed policy (`--tpm2-public-key-pcrs`) |
| `[TPM2]` | `Phases` | `enter-initrd` | Boot phases the PCR 11 policy is signed for |

Changing an option in `[UKI]` or `[TPM2]` rebuilds all UKIs on the next
update. Changing `PCRs`, `PCRsSigned` or `Phases` also requires running
`enroll-tpm2` again.

Keep `Phases` at `enter-initrd` unless TPM2-enrolled disks are unlocked from
the host's `/etc/crypttab` after switch-root. Adding
`enter-initrd:leave-initrd` lets code from the (unverified) root filesystem
unseal the key, too.

## Commands

| Command | Description |
|---|---|
| `sdbootupd status` | Show the systemd-boot and per-entry UKI status |
| `sdbootupd update` | Build UKIs and sync systemd-boot and the UKIs to the ESP |
| `sdbootupd cleanup` | Remove cached UKI builds that are no longer staged |
| `sdbootupd enroll-tpm2 [--key-only]` | Enroll TPM2 unlock for the configured disks |
| `sdbootupd enable-tpm2-autoenroll` | Add the LUKS keyfile and enable re-enrollment on every boot |
| `sdbootupd disable-tpm2-autoenroll` | Disable re-enrollment and optionally remove the keyfile |

`sdbootupd` and `sdbootupctl` are the same program.

## Building and releasing

```sh
make VERSION=x.y.z rpm    # binary RPM in ./x86_64/
make VERSION=x.y.z srpm   # source RPM
```

The Makefile's `VERSION` sets both the RPM version and the version reported
by the script. Pushing a `vX.Y.Z` tag builds the RPM in CI and attaches it
to a GitHub release.

## License

Apache-2.0, see [LICENSE](LICENSE).
