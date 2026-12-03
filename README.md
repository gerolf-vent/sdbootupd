# sdbootupd

[![Maintenance](https://img.shields.io/maintenance/yes/2026)](#)
[![Latest release](https://img.shields.io/github/v/release/gerolf-vent/sdbootupd)](https://github.com/gerolf-vent/sdbootupd/releases/latest)
[![Last commit](https://img.shields.io/github/last-commit/gerolf-vent/sdbootupd)](https://github.com/gerolf-vent/sdbootupd/commits/main)
[![Release build](https://img.shields.io/github/actions/workflow/status/gerolf-vent/sdbootupd/release.yml?label=release%20build)](https://github.com/gerolf-vent/sdbootupd/actions/workflows/release.yml)
[![Fedora Atomic](https://img.shields.io/badge/Fedora%20Atomic-44%20%7C%2045-51a2da?logo=fedora&logoColor=white)](docs/installation.md)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

sdbootupd replaces [bootupd](https://github.com/coreos/bootupd) on
[Fedora Atomic Desktops](https://fedoraproject.org/atomic-desktops/)
(Silverblue, Kinoite, …). It swaps the default shim + GRUB boot chain for
**systemd-boot** with **Unified Kernel Images (UKIs)** that are signed with
**your own Secure Boot key**, and seals the disk encryption key in the
**TPM2**.

> [!CAUTION]
> **DO NOT USE IN PRODUCTION. This project is experimental and for
> experienced Linux users only.** I use it for my own Fedora Silverblue
> setup until Fedora [bootc](https://bootc.dev/) with sealed UKIs and
> composefs is available. Maintenance will likely be dropped then. It's
> works quite well in every day operation, but is not optimized for memory
> efficiency and speed.

> [!TIP]
> **Set it up right after a fresh Fedora Atomic installation**, before you
> put any data on the machine. Then the worst case is reinstalling.

## Target setup

sdbootupd supports one setup, and the guides below lead to it:

- **systemd-boot with signed UKIs:** the firmware only trusts your own
  Secure Boot key. It boots systemd-boot and UKIs (kernel, initrd and
  command line in one signed file), all signed with that key.
- **TPM2-based full disk encryption:** the root filesystem is LUKS2
  encrypted and unlocked by the TPM2 without a passphrase. The key is sealed
  to signed PCR policies, so it is only released to your UKIs, only in the
  initrd before any volume was unlocked, and kernel updates don't require
  re-enrolling. The kernel command line pins the root volume by its volume
  key, so the initrd won't open a look-alike volume.
- **Encrypted `/boot`:** the partition with ostree's boot entries, kernels
  and initrds is LUKS2 encrypted too, and unlocked with a keyfile from the
  root filesystem. Otherwise, anyone with physical access could change what
  sdbootupd signs. Only the EFI system partition (ESP) stays unencrypted.

At every shutdown, sdbootupd builds a signed UKI for each ostree deployment
and syncs the UKIs and a signed systemd-boot to the ESP. See
[How it works](docs/how-it-works.md) for the details.

## Setup

Follow the [installation guide](docs/installation.md). It leads to the target
setup in five steps:

1. Replace bootupd with sdbootupd and run the first update.
2. Enroll your own Secure Boot key and set a firmware password.
3. Encrypt `/boot` with `sdbootupctl encrypt-boot`.
4. Set up TPM2 disk unlock for the root filesystem.
5. Remove GRUB, shim and bootupd leftovers.

For recovery, keep these safe and outside the machine:

- the firmware (UEFI setup) password,
- the LUKS passphrase of the root filesystem,
- the recovery passphrase of `/boot`,
- a backup of `/var/lib/sdbootupd/keys/` (your Secure Boot and PCR keys)

## Commands

| Command | Description |
|---|---|
| `sdbootupctl status` | Show the systemd-boot and per-entry UKI status |
| `sdbootupctl update` | Build UKIs and sync systemd-boot and the UKIs to the ESP |
| `sdbootupctl cleanup` | Remove cached UKI builds that are no longer staged |
| `sdbootupctl enroll-tpm2 [--key-only]` | Enroll TPM2 unlock for the configured disks |
| `sdbootupctl enable-tpm2-autoenroll` | Add the LUKS keyfile and enable re-enrollment on every boot |
| `sdbootupctl disable-tpm2-autoenroll` | Disable re-enrollment and optionally remove the keyfile |
| `sdbootupctl encrypt-boot [--device DEVICE] [--yes]` | Encrypt the `/boot` partition with LUKS2 and unlock it with a keyfile |

## Configuration

sdbootupd works without a configuration file. To change the defaults, it
reads `/etc/sdbootupd.conf`. All options are optional.
[`sdbootupd.conf.example`](sdbootupd.conf.example) documents them with their
defaults:

| Section | Option | Default | Meaning |
|---|---|---|---|
| `[UKI]` | `Microcode` | — | Microcode initrd to prepend to the UKI |
| `[UKI]` | `Splash` | — | Boot splash image (BMP) |
| `[UKI]` | `PCRBanks` | `sha256` | PCR banks to sign policies for |
| `[UKI]` | `EmergencyShell` | `no` | Allow the initrd's emergency shell (otherwise `rd.shell=0` is added) |
| `[TPM2]` | `Enabled` | `yes` | Embed signed PCR policies and allow enrollment |
| `[TPM2]` | `Disks` | LUKS volume of the root filesystem | LUKS devices to enroll (space or comma separated) |
| `[TPM2]` | `PCRs` | `7`, plus `13` and `15` pinned to zero | PCRs bound by value (`--tpm2-pcrs`, see [TPM2 disk unlock](docs/installation.md#tpm2-disk-unlock)) |
| `[TPM2]` | `PCRsSigned` | `11` | PCRs bound by signed policy (`--tpm2-public-key-pcrs`) |
| `[TPM2]` | `Phases` | `enter-initrd` | Boot phases the PCR 11 policy is signed for (see [Boot phases](docs/installation.md#boot-phases)) |

Changing an option in `[UKI]` or `[TPM2]` rebuilds all UKIs on the next
update. Changing `PCRs`, `PCRsSigned` or `Phases` also requires running
`sdbootupctl enroll-tpm2` again. Only full-line comments starting with `#`
are supported.

## Build

```sh
make VERSION=x.y.z rpm    # binary RPM in ./build/x86_64/
make VERSION=x.y.z srpm   # source RPM
```

## License

Apache-2.0, see [LICENSE](LICENSE).
