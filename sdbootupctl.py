#!/usr/bin/python3

import argparse
import getpass
import os
import shutil
import subprocess
import sys
import configparser
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

config = configparser.ConfigParser(
    comment_prefixes=('#',),
    delimiters=('=',),
    allow_no_value=False,
    interpolation=None
)
config.optionxform = lambda optionstr: str(optionstr)
config.read("/etc/sdbootupd.conf")

# Replaced with the package version at build time (see Makefile / spec)
VERSION = "@VERSION@"

CONF_BOOT_PATH = Path("/boot")
CONF_BOOT_ESP_PATH = Path("/boot/efi")
CONF_UKI_MICROCODE = Path(config.get("UKI", "Microcode")) if config.has_option("UKI", "Microcode") else None
CONF_UKI_SPLASH = Path(config.get("UKI", "Splash")) if config.has_option("UKI", "Splash") else None
CONF_UKI_PCR_BANKS = config.get("UKI", "PCRBanks", fallback="sha256")
CONF_TPM2_ENABLED = config.getboolean("TPM2", "Enabled", fallback=False)
CONF_TPM2_DISKS = [
    Path(disk) for disk in
    config.get("TPM2", "Disks", fallback="",).replace(",", " ").split()
    if disk
]
CONF_TPM2_PCRS = config.get("TPM2", "PCRs", fallback="0+7").strip()
CONF_TPM2_PCRS_SIGNED = config.get("TPM2", "PCRsSigned", fallback="11").strip()
CONF_TPM2_PHASES = config.get("TPM2", "Phases", fallback="enter-initrd,enter-initrd:leave-initrd").strip()
CONF_UKI_HASH = hashlib.sha256(json.dumps(dict(
    version=VERSION,
    uki_microcode=str(CONF_UKI_MICROCODE),
    uki_splash=str(CONF_UKI_SPLASH),
    uki_pcr_banks="|".join(CONF_UKI_PCR_BANKS),
    tpm2_enabled=CONF_TPM2_ENABLED,
    tpm2_config=dict(
        pcrs=CONF_TPM2_PCRS,
        pcrs_signed=CONF_TPM2_PCRS_SIGNED,
        phases=CONF_TPM2_PHASES,
    ) if CONF_TPM2_ENABLED else None,
), sort_keys=True).encode('utf-8')).hexdigest()

VAR_PATH = Path("/var/lib/sdbootupd")
KEYS_PATH = VAR_PATH / "keys"
SB_KEY_PATH = KEYS_PATH / "sb.key"
SB_CRT_PATH = KEYS_PATH / "sb.crt"
PCR_KEY_PATH = KEYS_PATH / "pcr.key"
PCR_PUB_PATH = KEYS_PATH / "pcr.pub"
LUKS_KEY_PATH = KEYS_PATH / "luks.key"
UKIS_PATH = VAR_PATH / "ukis"

UKIFY_BIN = Path("/usr/bin/ukify")
BOOTCTL_BIN = Path("/usr/bin/bootctl")
SYSTEMCTL_BIN = Path("/usr/bin/systemctl")
SYSTEMD_SBSIGN_BIN = Path("/usr/lib/systemd/systemd-sbsign")
SYSTEMD_CRYPTENROLL_BIN = Path("/usr/bin/systemd-cryptenroll")
OSTREE_BIN = Path("/usr/bin/ostree")
CRYPTSETUP_BIN = Path("/usr/bin/cryptsetup")

SYSTEMD_BOOT_EFI_PATH = Path("/usr/lib/systemd/boot/efi")
SYSTEMD_BOOT_EFI_FILENAME = "systemd-bootx64.efi"
DEFAULT_BOOT_EFI_FILENAME = "BOOTX64.EFI"

STAGE_LINK = VAR_PATH / "stage"

BUF_SIZE = 65536


@dataclass
class BLSEntry:
    title: str = ""
    version: str = ""
    linux: Path = Path()
    initrd: list[Path] = field(default_factory=list)
    options: dict[str, list[str]] = field(default_factory=dict)
    name: str = ""  # Name of file (without '.conf' suffix)
    hash: str = ""  # SHA-256 hash of (full) file contents

    def cmdline(self) -> str:
        if not self.options:
            return ""
        return " ".join((f"{k}={v}" if v else k) for k, vs in self.options.items() for v in vs)

def generate_ukify_config(entry: BLSEntry) -> str:
    result = "[UKI]\n"

    # Required options from BLS entry
    if entry.linux:
        result += f"Linux={CONF_BOOT_PATH / entry.linux.relative_to('/')}\n"
        if entry.linux.stem.startswith("vmlinuz-"):
            result += f"Uname={entry.linux.stem.removeprefix('vmlinuz-')}\n"
    if entry.initrd:
        result += f"Initrd={' '.join(str(CONF_BOOT_PATH / i.relative_to('/')) for i in entry.initrd)}\n"
    if entry.options:
        result += f"Cmdline={entry.cmdline()}\n"
        result += f"OSRelease=@{entry.options.get('ostree', [''])[0]}/etc/os-release\n"

    # Custom UKI options from config
    if CONF_UKI_MICROCODE:
        result += f"Microcode={CONF_UKI_MICROCODE}\n"
    if CONF_UKI_SPLASH:
        result += f"Splash={CONF_UKI_SPLASH}\n"
    if CONF_UKI_PCR_BANKS:
        result += f"PCRBanks={CONF_UKI_PCR_BANKS}\n"

    # Secure Boot options
    result += "SecureBootSigningTool=systemd-sbsign\n"
    result += f"SecureBootPrivateKey={SB_KEY_PATH}\n"
    result += f"SecureBootCertificate={SB_CRT_PATH}\n"
    result += f"SignKernel=true\n"

    # PCR options
    if CONF_TPM2_ENABLED:
        result += "[PCRSignature:tpm2]\n"
        result += f"PCRPrivateKey={PCR_KEY_PATH}\n"
        result += f"PCRPublicKey={PCR_PUB_PATH}\n"
        result += f"Phases={CONF_TPM2_PHASES}\n"

    return result


def parse_bls_entry(path: Path) -> BLSEntry:
    raw = path.read_text()
    lines = [l for l in raw.splitlines()]

    entry = BLSEntry(
        name=path.stem,
        hash=hashlib.sha256(raw.encode()).hexdigest(),
    )

    for line in lines:
        if not line.strip() or line.strip().startswith("#"):
            continue
        key, value = line.split(maxsplit=1)
        value = value.strip()
        if key == "title":
            entry.title = value
        elif key == "version":
            entry.version = value
        elif key == "linux":
            entry.linux = Path(value)
        elif key == "initrd":
            entry.initrd.append(Path(value))
        elif key == "options":
            entry.options = {}
            for opt in value.split():
                if "=" in opt:
                    opt_key, opt_value = opt.split("=", 1)
                    entry.options.setdefault(opt_key, []).append(opt_value)
                else:
                    entry.options.setdefault(opt, []).append("")

    return entry


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            data = f.read(BUF_SIZE)
            if not data:
                break
            h.update(data)
    return h.hexdigest()


def uki_hash(entry: BLSEntry) -> str:
    return hashlib.sha256((CONF_UKI_HASH + entry.hash).encode()).hexdigest()


def ensure_ostree_config():
    result = subprocess.run(
        [OSTREE_BIN, "config", "get", "sysroot.bootloader"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        print("Error: system does not appear to be using ostree", file=sys.stderr)
        os._exit(1)

    if result.stdout.decode().strip() != "none":
        result = subprocess.run(
            [OSTREE_BIN, "config", "set", "sysroot.bootloader", "none"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            sys.stderr.buffer.write(result.stderr)
            print("Error: failed to set ostree sysroot.bootloader=none", file=sys.stderr)
            os._exit(1)


def ensure_sb_key():
    if not KEYS_PATH.exists():
        os.mkdir(KEYS_PATH, 0o700)

    if not SB_KEY_PATH.is_file():
        if SB_CRT_PATH.exists():
            SB_CRT_PATH.unlink()
        result = subprocess.run(
            [
                UKIFY_BIN, "genkey",
                "--secureboot-private-key", SB_KEY_PATH,
                "--secureboot-certificate", SB_CRT_PATH,
            ],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        if result.returncode != 0:
            print("Error: failed to generate secure boot key", file=sys.stderr)
            os._exit(1)
        print("Generated secure boot key.")


def ensure_pcr_key():
    if not KEYS_PATH.exists():
        os.mkdir(KEYS_PATH, 0o700)

    if not PCR_KEY_PATH.is_file():
        if PCR_PUB_PATH.exists():
            PCR_PUB_PATH.unlink()
        result = subprocess.run(
            [
                UKIFY_BIN, "genkey",
                "--pcr-private-key", PCR_KEY_PATH,
                "--pcr-public-key", PCR_PUB_PATH,
            ],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        if result.returncode != 0:
            print("Error: failed to generate PCR keys", file=sys.stderr)
            os._exit(1)
        print("Generated PCR key.")


def ensure_systemd_boot():
    upstream_file_path = SYSTEMD_BOOT_EFI_PATH / SYSTEMD_BOOT_EFI_FILENAME
    upstream_hash = file_sha256(upstream_file_path)
    current_file_path = VAR_PATH / SYSTEMD_BOOT_EFI_FILENAME
    current_upstream_hash_path = VAR_PATH / f"{SYSTEMD_BOOT_EFI_FILENAME}.upstream.checksum"
    current_upstream_hash = current_upstream_hash_path.read_text().strip() if current_upstream_hash_path.exists() else ""

    if upstream_hash != current_upstream_hash:
        result = subprocess.run(
            [
                SYSTEMD_SBSIGN_BIN, "sign",
                "--private-key", SB_KEY_PATH,
                "--certificate", SB_CRT_PATH,
                "--output", current_file_path,
                upstream_file_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            sys.stderr.buffer.write(result.stderr)
            print(f"Error: failed to sign '{SYSTEMD_BOOT_EFI_FILENAME}'", file=sys.stderr)
            os._exit(1)
        print("Signed upstream systemd-boot.")

        current_upstream_hash_path.write_text(file_sha256(upstream_file_path))

    is_installed = subprocess.run(
        [BOOTCTL_BIN, "is-installed"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0

    if not is_installed:
        print("Installing systemd-boot on ESP...")
        result = subprocess.run(
            [
                BOOTCTL_BIN, "install",
                "--secure-boot-auto-enroll", "yes",
                "--private-key", SB_KEY_PATH,
                "--certificate", SB_CRT_PATH,
            ],
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        if result.returncode != 0:
            print("Error: failed to install systemd-boot", file=sys.stderr)
            os._exit(1)

    current_hash = file_sha256(current_file_path)
    esp_systemd_file_path = CONF_BOOT_ESP_PATH / "EFI/systemd" / SYSTEMD_BOOT_EFI_FILENAME
    esp_systemd_file_ok = esp_systemd_file_path.exists() and current_hash == file_sha256(esp_systemd_file_path)
    esp_default_file_path = CONF_BOOT_ESP_PATH / "EFI/BOOT" / DEFAULT_BOOT_EFI_FILENAME
    esp_default_file_ok = esp_default_file_path.exists() and current_hash == file_sha256(esp_default_file_path)
    try:
        if not esp_systemd_file_ok:
            shutil.copy(current_file_path, esp_systemd_file_path)
        if not esp_default_file_ok:
            shutil.copy(current_file_path, esp_default_file_path)
        if not esp_systemd_file_ok or not esp_default_file_ok:
            print("Copied signed systemd-boot to ESP.")
    except OSError as e:
        print(f"Error: failed to copy signed systemd-boot to ESP: {e}", file=sys.stderr)
        os._exit(1)

    if is_installed and esp_systemd_file_ok and esp_default_file_ok:
        print("Skipped systemd-boot update on ESP (already up to date).")


def build_stage():
    stage_name = "stage.0"
    if STAGE_LINK.exists():
        stage_target = Path(os.readlink(STAGE_LINK))
        if stage_target.stem == stage_name:
            stage_name = "stage.1"
    stage_path = VAR_PATH / stage_name
    if stage_path.exists():
        shutil.rmtree(stage_path)
    os.mkdir(stage_path, 0o750)

    if not UKIS_PATH.exists():
        os.mkdir(UKIS_PATH, 0o750)

    for entry_path in sorted((CONF_BOOT_PATH / "loader/entries").glob("*")):
        entry = parse_bls_entry(Path(entry_path))
        entry_uki_hash = uki_hash(entry)
        uki_path = UKIS_PATH / entry_uki_hash
        uki_config_path = uki_path / "uki.conf"
        uki_file_path = uki_path / "uki.efi"

        if not uki_path.exists():
            os.mkdir(uki_path, 0o750)

        if not uki_config_path.exists():
            uki_config_path.write_text(generate_ukify_config(entry))

        if not uki_file_path.exists():
            print(f"Generating UKI '{entry_uki_hash}' for '{entry.name}'...")
            result = subprocess.run(
                [
                    UKIFY_BIN, "build",
                    "--config", uki_config_path,
                    "--output", uki_file_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            if result.returncode != 0:
                sys.stderr.buffer.write(result.stderr)
                print(f"Error: failed to generate UKI '{entry_uki_hash}' for '{entry.name}'", file=sys.stderr)
                os._exit(1)

        os.symlink(f"../ukis/{entry_uki_hash}/uki.efi", stage_path / f"{entry.name}.efi")

    stage_new_path = VAR_PATH / "stage.new"
    if stage_new_path.exists():
        stage_new_path.unlink()
    os.symlink(stage_name, stage_new_path)
    os.rename(stage_new_path, STAGE_LINK)


def apply_stage():
    stage_files = [f for f in STAGE_LINK.iterdir() if f.is_file()]
    stage_files.sort(key=lambda f: f.name, reverse=True)
    stage_filenames = {f.name for f in stage_files}

    if len(stage_files) == 0:
        print("Warning: No UKI entries found, skipping ESP update.")
        return

    esp_path = CONF_BOOT_ESP_PATH / "EFI/Linux"

    if not esp_path.exists():
        esp_path.mkdir(parents=True, mode=0o750)

    esp_files = [f for f in esp_path.iterdir() if f.is_file()]
    esp_files.sort(key=lambda f: f.name, reverse=True)
    esp_filenames = {f.name for f in esp_files}

    esp_file_hashes = {}
    for esp_file_path in esp_files:
        esp_file_hash = file_sha256(esp_file_path)
        esp_file_hashes[esp_file_path.name] = esp_file_hash

    for stage_file_path in stage_files:
        stage_file_hash = file_sha256(stage_file_path)
        if stage_file_path.name in esp_filenames:
            if stage_file_hash == esp_file_hashes[stage_file_path.name]:
                print(f"Skipped UKI '{stage_file_path.name}' on ESP (already up to date).")
                continue
        esp_file_path = esp_path / stage_file_path.name

        old_file_path = None
        for esp_file_name in esp_filenames:
            if esp_file_name in esp_file_hashes and esp_file_hashes[esp_file_name] == stage_file_hash:
                old_file_path = esp_path / esp_file_name
                esp_file_hashes.pop(esp_file_name, None)
                break

        if old_file_path and old_file_path.exists():
            print(f"Relocating UKI '{stage_file_path.name}' on ESP (same content, different name)...")
            if esp_file_path.exists():
                os.unlink(esp_file_path)
            os.rename(old_file_path, esp_file_path)
        else:
            shutil.copy(stage_file_path, esp_file_path)
            if stage_file_path.name in esp_filenames:
                print(f"Updated UKI '{stage_file_path.name}' on ESP.")
            else:
                print(f"Added UKI '{stage_file_path.name}' to ESP.")
        esp_file_hashes.pop(stage_file_path.name, None)

    for esp_file_path in esp_files:
        if esp_file_path.name not in stage_filenames and esp_file_path.exists():
            esp_file_path.unlink()
            print(f"Removed stale UKI '{esp_file_path.name}' from ESP.")



def remove_stale_ukis():
    used_uki_hashes = set()

    for uki_link in STAGE_LINK.iterdir():
        if uki_link.is_symlink():
            target = Path(os.readlink(uki_link))
            if target.parts[-3] == "ukis":
                used_uki_hashes.add(target.parts[-2])

    for uki_hash_path in UKIS_PATH.iterdir():
        if uki_hash_path.is_dir() and uki_hash_path.name not in used_uki_hashes:
            shutil.rmtree(uki_hash_path)
            print(f"Removed stale UKI '{uki_hash_path.name}'.")


def ensure_luks_key():
    if not KEYS_PATH.exists():
        os.mkdir(KEYS_PATH, 0o700)

    if not LUKS_KEY_PATH.is_file():
        LUKS_KEY_PATH.touch(mode=0o600)
        with open(LUKS_KEY_PATH, 'wb') as f:
            f.write(os.urandom(4096))
        print("Generated LUKS key.")


def check_passphrase(disk: Path, passphrase: str) -> bool:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksOpen", "--test-passphrase", disk],
        input=passphrase.encode(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 2:
        return False
    sys.stderr.buffer.write(result.stderr)
    print(f"Error: failed to open device '{disk}'", file=sys.stderr)
    os._exit(1)


def prompt_passphrase(disk: Path, passphrases: dict[str, bool]) -> str | None:
    for p in passphrases:
        if check_passphrase(disk, p):
            return p

    for _ in range(3):
        p = getpass.getpass(f"Enter passphrase for '{disk}': ")
        if check_passphrase(disk, p):
            return p
        else:
            print("Incorrect passphrase, try again.")

    print(f"Error: no valid passphrase for device '{disk}'", file=sys.stderr)
    return None


def check_luks_key_enrolled(disk: Path) -> bool:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksOpen", "--test-passphrase", "--key-file", LUKS_KEY_PATH, disk],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode == 0:
        return True
    if result.returncode != 2:
        sys.stderr.buffer.write(result.stderr)
        print(f"Error: failed to open device '{disk}'", file=sys.stderr)
    return False


def enroll_tpm2(disks: list[Path], only_key=False):
    if not CONF_TPM2_PCRS and not CONF_TPM2_PCRS_SIGNED:
        print("Error: no PCRs configured for TPM2 enrollment", file=sys.stderr)
        os._exit(1)

    passphrases = {}
    success = True

    for disk in disks:
        if not disk.exists():
            print(f"Error: device '{disk}' does not exist.", file=sys.stderr)
            continue

        args = [
            SYSTEMD_CRYPTENROLL_BIN,
            "--tpm2-device=auto"
        ]
        if CONF_TPM2_PCRS:
            args.append(f"--tpm2-pcrs={CONF_TPM2_PCRS}")
        if CONF_TPM2_PCRS_SIGNED:
            args.append(f"--tpm2-public-key={PCR_PUB_PATH}")
            args.append(f"--tpm2-public-key-pcrs={CONF_TPM2_PCRS_SIGNED}")

        passphrase = ""

        if not check_luks_key_enrolled(disk):
            if only_key:
                print(f"Error: Cannot unlock device '{disk}'", file=sys.stderr)
                success = False
                continue
            passphrase = prompt_passphrase(disk, passphrases)
            if passphrase is None:
                success = False
                continue
            passphrases[passphrase] = True
        else:
            args.append(f"--unlock-key-file={LUKS_KEY_PATH}")

        args.append(disk)

        result = subprocess.run(
            args,
            input=passphrase.encode() if passphrase else None,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            print(f"Error: failed to enroll TPM2 for device '{disk}'", file=sys.stderr)

    if not success:
        os._exit(1)


def ensure_luks_key_enrolled(disks: list[Path]):
    passphrases = {}
    success = True

    for disk in disks:
        print(f"Checking device '{disk}'...")
        if not disk.exists():
            print(f"Error: device '{disk}' does not exist.", file=sys.stderr)
            success = False
            continue

        if check_luks_key_enrolled(disk):
            print(f"Skipping '{disk}' (already enrolled)")
            continue

        passphrase = prompt_passphrase(disk, passphrases)
        if passphrase is None:
            success = False
            continue
        passphrases[passphrase] = True

        print(f"Adding keyfile to '{disk}'...")
        result = subprocess.run(
            [CRYPTSETUP_BIN, "luksAddKey", disk, LUKS_KEY_PATH],
            input=passphrase.encode(),
            stdout=sys.stdout,
            stderr=sys.stderr,
        )
        if result.returncode != 0:
            print(f"Error: failed to add keyfile to '{disk}'", file=sys.stderr)
            success = False
            continue

    if not success:
        os._exit(1)


def ensure_luks_key_removed(disks: list[Path]):
    if not LUKS_KEY_PATH.exists():
        return

    for disk in disks:
        result = subprocess.run(
            [CRYPTSETUP_BIN, "luksRemoveKey", disk, LUKS_KEY_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if result.returncode != 0:
            sys.stderr.buffer.write(result.stderr)
            print(f"Error: failed to remove keyfile from '{disk}'.", file=sys.stderr)
        else:
            print(f"Removed keyfile from '{disk}'.")


def set_systemd_tpm2_autoenroll_service_enabled(enabled: bool):
    subprocess.run(
        [
            SYSTEMCTL_BIN,
            "enable" if enabled else "disable",
            "sdbootupd-tpm2-autoenroll.service",
        ],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )


def cmd_status(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    upstream_file_path = SYSTEMD_BOOT_EFI_PATH / SYSTEMD_BOOT_EFI_FILENAME
    current_file_path = VAR_PATH / SYSTEMD_BOOT_EFI_FILENAME
    current_upstream_hash_path = VAR_PATH / f"{SYSTEMD_BOOT_EFI_FILENAME}.upstream.checksum"

    is_installed = subprocess.run(
        [BOOTCTL_BIN, "is-installed"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0

    print("systemd-boot:")
    print(f"  Installed:  {'yes' if is_installed else 'no'}")

    if current_upstream_hash_path.exists() and current_file_path.exists():
        stored_upstream_hash = current_upstream_hash_path.read_text().strip()
        signed_hash = file_sha256(current_file_path)
        esp_systemd_path = CONF_BOOT_ESP_PATH / "EFI/systemd" / SYSTEMD_BOOT_EFI_FILENAME
        esp_default_path = CONF_BOOT_ESP_PATH / "EFI/BOOT" / DEFAULT_BOOT_EFI_FILENAME
        if file_sha256(upstream_file_path) != stored_upstream_hash:
            sdboot_status = "needs signing (upstream updated)"
        elif not esp_systemd_path.exists() or not esp_default_path.exists():
            sdboot_status = "needs update (not on ESP)"
        elif file_sha256(esp_systemd_path) != signed_hash or file_sha256(esp_default_path) != signed_hash:
            sdboot_status = "needs update (ESP out of sync)"
        else:
            sdboot_status = "up to date"
    else:
        sdboot_status = "not yet signed"

    print(f"  Status:     {sdboot_status}")
    print()

    print("UKI entries:")
    entries_path = CONF_BOOT_PATH / "loader/entries"
    entries = sorted(entries_path.glob("*.conf")) if entries_path.exists() else []
    if not entries:
        print("  (none found)")
        return

    for entry_path in entries:
        entry = parse_bls_entry(entry_path)
        uki_file_path = UKIS_PATH / uki_hash(entry) / "uki.efi"
        esp_uki_path = CONF_BOOT_ESP_PATH / "EFI/Linux" / f"{entry.name}.efi"

        if not uki_file_path.exists():
            uki_status = "not built"
        elif not esp_uki_path.exists():
            uki_status = "built, not on ESP"
        elif file_sha256(uki_file_path) != file_sha256(esp_uki_path):
            uki_status = "needs update (ESP out of sync)"
        else:
            uki_status = "up to date"

        label = entry.title or entry.name
        print(f"  {label:<40} {uki_status}")


def cmd_update(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    try:
        os.mkdir(VAR_PATH, 0o750)
    except FileExistsError:
        pass

    ensure_ostree_config()
    ensure_sb_key()
    ensure_pcr_key()
    build_stage()
    apply_stage()
    ensure_systemd_boot()


def cmd_cleanup(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    remove_stale_ukis()


def cmd_enroll_tpm2(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    if not CONF_TPM2_ENABLED:
        print("Error: TPM2 support is disabled in configuration", file=sys.stderr)
        os._exit(1)

    ensure_pcr_key()
    enroll_tpm2(CONF_TPM2_DISKS, args.key_only)


def cmd_enable_tpm2_autoenroll(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    if not CONF_TPM2_ENABLED:
        print("Error: TPM2 support is disabled in configuration", file=sys.stderr)
        os._exit(1)

    print(f"""This command will add the keyfile '{LUKS_KEY_PATH}'
to all disks listed below. Be aware that anyone with root access on
your system will be able to use this keyfile to unlock these disks
now and in the future.\n\nAffected disks:""")

    for disk in CONF_TPM2_DISKS:
        print(f"  {disk}")

    response = input("\nType 'yes' in all caps to continue: ")
    if response != "YES":
        print("Aborting.")
        os._exit(0)

    ensure_luks_key()
    ensure_luks_key_enrolled(CONF_TPM2_DISKS)
    set_systemd_tpm2_autoenroll_service_enabled(True)


def cmd_disable_tpm2_autoenroll(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    set_systemd_tpm2_autoenroll_service_enabled(False)

    if LUKS_KEY_PATH.exists():
        response = input("Remove LUKS key from disks? (Y/n): ")
        if response.lower() in ("y", "yes", ""):
            ensure_luks_key_removed(CONF_TPM2_DISKS)
        response = input("Remove LUKS keyfile? (Y/n): ")
        if response.lower() in ("y", "yes", ""):
            if LUKS_KEY_PATH.exists():
                LUKS_KEY_PATH.unlink()


def main():
    parser = argparse.ArgumentParser(
        description="Drop-in bootupd replacement for Fedora Atomic Desktops using systemd-boot with UKI and Secure Boot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    subparsers.required = True

    p_status = subparsers.add_parser("status", help="Show the status of systemd-boot and UKI entries")
    p_status.set_defaults(func=cmd_status)

    p_update = subparsers.add_parser("update", help="Update the ESP to match the current bootloader entries")
    p_update.set_defaults(func=cmd_update)

    p_cleanup = subparsers.add_parser("cleanup", help="Remove stale UKI builds (does not effect ESP)")
    p_cleanup.set_defaults(func=cmd_cleanup)

    p_enroll_tpm2 = subparsers.add_parser("enroll-tpm2", help="Enroll TPM2 unlock for configured disks")
    p_enroll_tpm2.add_argument("--key-only", action="store_true", help="Only use the existing keyfile for enrollment")
    p_enroll_tpm2.set_defaults(func=cmd_enroll_tpm2)

    p_enable_tpm2_autoenroll = subparsers.add_parser("enable-tpm2-autoenroll", help="Configures a service to automatically enroll TPM2 disk unlock after every successfull boot")
    p_enable_tpm2_autoenroll.set_defaults(func=cmd_enable_tpm2_autoenroll)

    p_disable_tpm2_autoenroll = subparsers.add_parser("disable-tpm2-autoenroll", help="Disable the TPM2 auto-enrollment service")
    p_disable_tpm2_autoenroll.set_defaults(func=cmd_disable_tpm2_autoenroll)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
