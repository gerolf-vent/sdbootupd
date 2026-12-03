# Installation

These steps lead to the [target setup](../README.md#target-setup). Do them
in this order, right after a fresh installation:

1. [Replace bootupd](#replacing-bootupd) with sdbootupd and run the
   [first update](#first-update).
2. Enroll your own [Secure Boot](#secure-boot) key and set a firmware
   password.
3. [Encrypt /boot](#encrypted-boot).
4. Set up [TPM2 disk unlock](#tpm2-disk-unlock) for the root filesystem.
5. [Clean up](#cleanup) GRUB, shim and bootupd leftovers.

## Requirements

- An x86_64 machine with UEFI, Secure Boot and a TPM 2.0 chip. The firmware
  must let you clear the Secure Boot keys (Setup Mode).
- A **firmware (UEFI setup) password**, set once your keys are enrolled
  (see [Secure Boot](#secure-boot)). Without it, anyone with physical access
  can turn off Secure Boot or put it back into Setup Mode.
- A **fresh installation** of a Fedora Atomic Desktop, with:
  - disk encryption enabled in the installer (LUKS2 root filesystem),
  - the default partitions: a separate `/boot` partition and the ESP
    mounted at `/boot/efi`,
  - both `/boot` and the ESP at least **2 GB** in size.

> [!WARNING]
> The installer's automatic partitioning creates an ESP that is too small.
> Choose custom partitioning and set the sizes yourself. The ESP is hard to
> grow after the installation.
>
> sdbootupd puts a UKI (kernel and initrd, about 260 MB) on the ESP for
> every deployment. If they don't fit, sdbootupd deletes older UKIs to make
> room, so you lose the rollback entries. If even the latest UKI
> doesn't fit, the update fails, and the system may no longer boot once
> ostree removes the deployments the remaining UKIs point to.

## Replacing bootupd

Build the RPM, or download the one for your Fedora version (`.fc<version>.`
in the file name) from the releases:

```sh
make VERSION=0.3.2 rpm
```

bootupd is part of the base image, so remove it and layer sdbootupd in its
place:

```sh
sudo rpm-ostree override remove bootupd --install ./build/x86_64/sdbootupd-0.3.2-1.*.x86_64.rpm
```

If you build your own image, install the package in the Containerfile
instead.

## First update

After rebooting into the new deployment, run the first update by hand:

```sh
sudo sdbootupctl update
sudo sdbootupctl status
```

This generates the keys, builds the UKIs and installs systemd-boot. From then
on, updates happen automatically on every shutdown.

Back up `/var/lib/sdbootupd/keys/` now. It holds your Secure Boot and PCR
signing keys.

## Secure Boot

> [!CAUTION]
> Once enrolled, the firmware trusts **only your key**. Firmware drivers
> (option ROMs) of GPUs or NICs signed with Microsoft's UEFI CA will no
> longer load. On some machines that means no display before the OS boots,
> or a machine that won't boot at all. Windows and other distributions won't
> boot with Secure Boot on either.

The firmware has to trust your own key. `bootctl install` puts enrollment
files for your key (PK, KEK and db) into `loader/keys/auto/` on the ESP.

1. Reboot into the firmware setup and put Secure Boot into **Setup Mode**
   (often called "Clear Secure Boot keys" or "Reset to Setup Mode").
2. Boot systemd-boot. Depending on `secure-boot-enroll` in
   `/boot/efi/loader/loader.conf`, it either enrolls the keys automatically
   or offers an *Enroll Secure Boot keys* menu entry.
3. Turn Secure Boot back on if the firmware didn't do it already, then check
   the result with `bootctl status`.
4. Set a **firmware password** for the UEFI setup, so the Secure Boot
   settings and keys can't be changed without it. Many firmwares only allow
   clearing the Secure Boot keys while no password is set, so set it after
   enrolling. Store the password with your other recovery secrets.

The TPM2 policy binds PCR 7, so changed Secure Boot settings don't release
the disk key by themselves. But the next boot then asks for the LUKS
passphrase, and it can't show whether the boot chain is still yours. With
[automatic re-enrollment](#automatic-re-enrollment), typing the passphrase
also enrolls the TPM2 for the changed state. The firmware password prevents
the change in the first place.

## Encrypted /boot

`/boot` holds ostree's boot entries, kernels and initrds, and is
unencrypted by default. An attacker could alter the initrd or kernel there
and so let sdbootupd generate signed UKIs with malicious content for Secure
Boot.

`sdbootupctl encrypt-boot` encrypts the `/boot` partition with LUKS2 and
keeps its contents. The ESP at `/boot/efi` stays unencrypted.

```sh
sudo sdbootupctl encrypt-boot [--device /dev/<partition>] [--yes]
```

The command is idempotent: if it fails or is interrupted, fix the cause and
run it again. It refuses to run without an encrypted root filesystem, with a
staged deployment or in FIPS mode. It asks for a **recovery passphrase**;
store it safely.

Result:

| What | State |
|---|---|
| Keyfile | `/etc/cryptsetup-keys.d/boot.key` on the encrypted root filesystem |
| `/etc/crypttab` | `boot UUID=<luks-uuid> /etc/cryptsetup-keys.d/boot.key luks` |
| `/etc/fstab` | `UUID=<ext4-uuid> /boot ext4 <original options>,rw` |

`/boot` is unlocked by the booted system after switch-root, not in the
initrd, so it doesn't interact with the TPM2 policy. After the next reboot,
`findmnt /boot` should show `/dev/mapper/boot`. GRUB can no longer boot the
system.

## TPM2 disk unlock

The root filesystem is unlocked by the TPM2 without a passphrase. Each UKI
carries PCR 11 policies signed with your PCR key, and the LUKS volume is
enrolled with a policy that releases the key only if:

| PCR | Must be | Fails if |
|---|---|---|
| 7 | its current value | Secure Boot settings or keys changed |
| 11 | signed for `enter-initrd` | another UKI booted, or the initrd was left |
| 13 | all zeros | a system extension was added to the initrd (from the ESP) |
| 15 | all zeros | a volume was already unlocked, e.g. a fake root volume |

PCR 13 and 15 are given as fixed values (`13:sha256=00…`), because
enrollment runs on the booted host, where PCR 15 is no longer zero. Kernel
updates don't require re-enrolling. This relies on the
[encrypted /boot](#encrypted-boot).

The initrd needs TPM2 support (the dracut `tpm2-tss` module). Then:

```sh
sudo sdbootupctl update
systemctl reboot
sudo sdbootupctl enroll-tpm2
systemctl reboot
```

`enroll-tpm2` asks for the LUKS passphrase twice: once to enroll the TPM2,
once to read the volume key for pinning. It enrolls the LUKS volume
behind `/sysroot` (set `Disks=` to choose others) and replaces any earlier
TPM2 enrollment. It also sets the kernel command line with
`rpm-ostree kargs`, which takes effect after the reboot.

Result:

| What | State |
|---|---|
| LUKS volume | TPM2 key slot bound to `PCRs` and `PCRsSigned` |
| Kernel command line | `rd.luks.options=tpm2-device=auto,tpm2-measure-pcr=yes` |
| | `rd.luks.options=<uuid>=tpm2-device=auto,tpm2-measure-pcr=yes,fixate-volume-key=<id>` |

- `tpm2-measure-pcr=yes` measures the volume key into PCR 15 after
  unlocking, so the TPM2 key can only be unsealed before any volume is open.
- `fixate-volume-key=` pins the volume: the initrd refuses a volume with the
  same UUID but a different volume key, even with that volume's passphrase.
  It needs systemd 260 or later; on older versions `enroll-tpm2` skips it.

After the reboot the root filesystem unlocks without a passphrase, and
`systemd-analyze pcrs 13 15` shows PCR 13 as all zeros and PCR 15 as
non-zero. If the TPM2 refuses to unseal, the passphrase prompt appears.

> [!IMPORTANT]
> - **One TPM2-unlocked volume only.** Opening it changes PCR 15, so a
>   second volume can't be unsealed. Unlock other volumes with keyfiles, or
>   remove `15:…` from `PCRs` and run `enroll-tpm2` again.
> - **Re-encrypting the volume** changes its volume key, and the pinned
>   volume no longer opens, not even with the passphrase. Run `enroll-tpm2`
>   again *before* rebooting.
> - **The per-volume `rd.luks.options=<uuid>=`** replaces the global options
>   for that volume. Run `enroll-tpm2` again after changing the global ones.

### Boot phases

Keep `Phases` at `enter-initrd` unless TPM2-enrolled disks are unlocked from
the host's `/etc/crypttab` after switch-root. Adding
`enter-initrd:leave-initrd` lets code from the (unverified) root filesystem
unseal the key, too.

### Automatic re-enrollment

Firmware and dbx (Secure Boot revocation list) updates change PCR 7. You
then have to type the passphrase and run `enroll-tpm2` again. To do this
automatically after every boot:

```sh
sudo sdbootupctl enable-tpm2-autoenroll
```

This adds a random keyfile (`/var/lib/sdbootupd/keys/luks.key`) to the
enrolled volume and enables `sdbootupd-tpm2-autoenroll.service`.

> [!NOTE]
> Anyone with root access can use the keyfile to unlock the volume, now and
> later. `sudo sdbootupctl disable-tpm2-autoenroll` disables the service and
> offers to remove the keyfile.

## Cleanup

Once systemd-boot boots your UKIs with Secure Boot on, GRUB and shim are no
longer used. Remove them from the base image:

```sh
sudo rpm-ostree override remove \
    grub2-common grub2-efi-ia32 grub2-efi-x64 grub2-pc grub2-pc-modules \
    grub2-tools grub2-tools-minimal os-prober shim-ia32 shim-x64
```

The exact list depends on the image: `rpm -qa 'grub2-*' 'shim-*' os-prober`
shows what's installed. Reboot to apply it.

Then remove the files they left behind on `/boot` and the ESP:

```sh
sudo rm -rf /boot/grub2 /boot/bootupd-state.json
sudo rm -rf /boot/efi/EFI/fedora
sudo rm -f /boot/efi/EFI/BOOT/{BOOTIA32.EFI,fbx64.efi,fbia32.efi,mmx64.efi,mmia32.efi}
```

> [!CAUTION]
> Keep `/boot/efi/EFI/BOOT/BOOTX64.EFI`: it's the signed systemd-boot that
> sdbootupd installs as fallback. Also keep `EFI/systemd/`, `EFI/Linux/` and
> `loader/`. Check with `sudo ls -R /boot/efi/EFI` before deleting.

Finally, remove the firmware's boot entry for shim. `efibootmgr` lists the
entries; delete the one named `Fedora` (pointing to `\EFI\fedora\shimx64.efi`)
and keep `Linux Boot Manager`:

```sh
efibootmgr
sudo efibootmgr --delete-bootnum --bootnum <XXXX>
```
