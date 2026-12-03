#!/usr/bin/python3

import argparse
import os
import shutil
import subprocess
import sys
import configparser
import functools
import hashlib
import hmac
import json
import re
import tempfile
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
CONF_UKI_EMERGENCY_SHELL = config.getboolean("UKI", "EmergencyShell", fallback=False)
CONF_TPM2_ENABLED = config.getboolean("TPM2", "Enabled", fallback=True)
CONF_TPM2_DISKS = [
    Path(disk) for disk in
    config.get("TPM2", "Disks", fallback="",).replace(",", " ").split()
    if disk
]
# PCR 7 by its current value, PCR 13 (sysexts) and PCR 15 (volume keys, system
# identity) pinned to zero: nothing may have been measured into them yet
TPM2_PCRS_DEFAULT = f"7+13:sha256={'0' * 64}+15:sha256={'0' * 64}"
CONF_TPM2_PCRS = config.get("TPM2", "PCRs", fallback=TPM2_PCRS_DEFAULT).strip()
CONF_TPM2_PCRS_SIGNED = config.get("TPM2", "PCRsSigned", fallback="11").strip()
CONF_TPM2_PHASES = config.get("TPM2", "Phases", fallback="enter-initrd").strip()
CONF_UKI_HASH = hashlib.sha256(json.dumps(dict(
    version=VERSION,
    uki_microcode=str(CONF_UKI_MICROCODE),
    uki_splash=str(CONF_UKI_SPLASH),
    uki_pcr_banks=CONF_UKI_PCR_BANKS,
    uki_emergency_shell=CONF_UKI_EMERGENCY_SHELL,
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
RPM_OSTREE_BIN = Path("/usr/bin/rpm-ostree")
CRYPTSETUP_BIN = Path("/usr/bin/cryptsetup")
BLKID_BIN = Path("/usr/bin/blkid")
LSBLK_BIN = Path("/usr/bin/lsblk")
FINDMNT_BIN = Path("/usr/bin/findmnt")
MOUNT_BIN = Path("/usr/bin/mount")
SYSTEMD_ESCAPE_BIN = Path("/usr/bin/systemd-escape")
WIPEFS_BIN = Path("/usr/bin/wipefs")
MKFS_BIN = Path("/usr/bin/mkfs.ext4")
TAR_BIN = Path("/usr/bin/tar")
RESTORECON_BIN = Path("/usr/bin/restorecon")

FSTAB_PATH = Path("/etc/fstab")
CRYPTTAB_PATH = Path("/etc/crypttab")

# /boot is unlocked by a static crypttab entry with a keyfile on the encrypted
# root filesystem
BOOT_CRYPT_NAME = "boot"
BOOT_KEY_PATH = Path("/etc/cryptsetup-keys.d/boot.key")
BOOT_MAPPER_PATH = Path("/dev/mapper") / BOOT_CRYPT_NAME
BOOT_FSTYPE = "ext4"
BOOT_BACKUP_PATH = Path("/var/tmp/sdbootupd-boot.tar")
TAR_OPTS = ["--numeric-owner", "--preserve-permissions", "--acls", "--selinux", "--xattrs", "--xattrs-include=*"]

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
    init_args: list[str] = field(default_factory=list)  # Arguments after "--", passed to init
    name: str = ""  # Name of file (without '.conf' suffix)
    hash: str = ""  # SHA-256 hash of (full) file contents

    def cmdline(self) -> str:
        args = [(f"{k}={v}" if v else k) for k, vs in self.options.items() for v in vs]
        if self.init_args:
            args += ["--", *self.init_args]
        return " ".join(args)


def split_cmdline(cmdline: str) -> list[str]:
    """Splits a kernel command line at whitespace outside of double quotes,
    keeping the quotes (as the kernel does)."""
    args = []
    current = ""
    in_quotes = False
    for c in cmdline:
        if c == '"':
            in_quotes = not in_quotes
        if c.isspace() and not in_quotes:
            if current:
                args.append(current)
            current = ""
        else:
            current += c
    if current:
        args.append(current)
    return args

def uki_cmdline(entry: BLSEntry) -> str:
    """Returns the kernel command line for the UKI of entry. Unless enabled in
    the config, it disables the initrd's emergency shell: after the root
    filesystem was unlocked by the TPM2, it would give anyone at the console
    a root shell with access to it. dracut then halts the boot instead."""
    if CONF_UKI_EMERGENCY_SHELL:
        return entry.cmdline()
    options = {k: v for k, v in entry.options.items() if k not in ("rd.shell", "rd.break", "rdshell", "rdbreak")}
    options["rd.shell"] = ["0"]
    return BLSEntry(options=options, init_args=entry.init_args).cmdline()


def generate_ukify_config(entry: BLSEntry) -> str:
    result = "[UKI]\n"

    # Required options from BLS entry
    if entry.linux:
        result += f"Linux={CONF_BOOT_PATH / entry.linux.relative_to('/')}\n"
        if entry.linux.name.startswith("vmlinuz-"):
            result += f"Uname={entry.linux.name.removeprefix('vmlinuz-')}\n"
    if entry.initrd:
        result += f"Initrd={' '.join(str(CONF_BOOT_PATH / i.relative_to('/')) for i in entry.initrd)}\n"
    if entry.options:
        result += f"Cmdline={uki_cmdline(entry)}\n"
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
    if sign_initrd_pcrs():
        # Additional PCR policies bound to the initrd phase and the "initrd"
        # policy reference, used e.g. by systemd-tpm2-setup-early.service
        result += "SignInitrdPCRs=true\n"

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
        parts = line.split(maxsplit=1)
        key = parts[0]
        value = parts[1].strip() if len(parts) > 1 else ""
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
            entry.init_args = []
            args = split_cmdline(value)
            if "--" in args:
                entry.init_args = args[args.index("--") + 1:]
                args = args[:args.index("--")]
            for opt in args:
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


def copy_atomic(src: Path, dst: Path):
    """Copies a file so that dst is either the old or the complete new file,
    even if the copy is interrupted (e.g. by a power loss at shutdown)."""
    tmp = dst.with_name(f"{dst.name}.tmp")
    try:
        shutil.copyfile(src, tmp)
        with open(tmp, 'rb') as f:
            os.fsync(f.fileno())
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def free_space_needed(path: Path, size: int) -> int:
    """Returns the free space needed on the file system of path to write a
    file of size bytes: whole blocks, plus one for the directory entry."""
    block_size = os.statvfs(path).f_frsize
    return (size + block_size - 1) // block_size * block_size + block_size


def free_space(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


@functools.cache
def ukify_supports_sign_initrd_pcrs() -> bool:
    """Returns whether ukify can additionally sign PCR policies that can only
    be satisfied from the initrd (SignInitrdPCRs=, systemd 262 and later)."""
    result = subprocess.run(
        [UKIFY_BIN, "build", "--help"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return b"--sign-initrd-pcrs" in result.stdout


def sign_initrd_pcrs() -> bool:
    return CONF_TPM2_ENABLED and ukify_supports_sign_initrd_pcrs()


def uki_hash(entry: BLSEntry) -> str:
    # Rebuild the UKIs once ukify can sign the initrd PCR policies
    extra = "sign-initrd-pcrs" if sign_initrd_pcrs() else ""
    return hashlib.sha256((CONF_UKI_HASH + entry.hash + extra).encode()).hexdigest()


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
            copy_atomic(current_file_path, esp_systemd_file_path)
        if not esp_default_file_ok:
            copy_atomic(current_file_path, esp_default_file_path)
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
        if stage_target.name == stage_name:
            stage_name = "stage.1"
    stage_path = VAR_PATH / stage_name
    if stage_path.exists():
        shutil.rmtree(stage_path)
    os.mkdir(stage_path, 0o750)

    if not UKIS_PATH.exists():
        os.mkdir(UKIS_PATH, 0o750)

    for entry_path in sorted((CONF_BOOT_PATH / "loader/entries").glob("*.conf")):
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

    # UKIs on the ESP that are up to date in this run; they are never removed
    # to make room for an older one
    installed_filenames = set()

    def remove_esp_file(esp_file_path: Path):
        esp_file_path.unlink()
        esp_filenames.discard(esp_file_path.name)
        esp_file_hashes.pop(esp_file_path.name, None)
        print(f"Removed UKI '{esp_file_path.name}' from ESP to free space.")

    def ensure_esp_space(stage_file_path: Path) -> bool:
        """Removes UKIs from the ESP until stage_file_path fits: first the one
        it replaces, then stale ones, then the oldest. Returns False, without
        removing anything, if it wouldn't fit even then."""
        needed = free_space_needed(esp_path, stage_file_path.stat().st_size)
        available = free_space(esp_path)
        if available >= needed:
            return True
        candidates = sorted(
            (f for f in esp_path.iterdir()
             if f.is_file() and f.name not in installed_filenames),
            key=lambda f: (f.name != stage_file_path.name, f.name in stage_filenames, f.name),
        )
        if available + sum(f.stat().st_size for f in candidates) < needed:
            return False
        for candidate in candidates:
            remove_esp_file(candidate)
            if free_space(esp_path) >= needed:
                return True
        return False

    for stage_index, stage_file_path in enumerate(stage_files):
        stage_file_hash = file_sha256(stage_file_path)
        if esp_file_hashes.get(stage_file_path.name) == stage_file_hash:
            print(f"Skipped UKI '{stage_file_path.name}' on ESP (already up to date).")
            esp_file_hashes.pop(stage_file_path.name, None)
            installed_filenames.add(stage_file_path.name)
            continue
        esp_file_path = esp_path / stage_file_path.name
        is_update = stage_file_path.name in esp_filenames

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
            copied = ensure_esp_space(stage_file_path)
            if copied:
                try:
                    copy_atomic(stage_file_path, esp_file_path)
                except OSError as e:
                    print(f"Error: failed to copy UKI '{stage_file_path.name}' to ESP: {e}", file=sys.stderr)
                    copied = False
            if not copied:
                if stage_index == 0:
                    print(f"Error: not enough space on ESP for the latest UKI '{stage_file_path.name}'", file=sys.stderr)
                    os._exit(1)
                print(f"Warning: Skipped UKI '{stage_file_path.name}' (not enough space on ESP).", file=sys.stderr)
                continue
            if is_update:
                print(f"Updated UKI '{stage_file_path.name}' on ESP.")
            else:
                print(f"Added UKI '{stage_file_path.name}' to ESP.")
        esp_file_hashes.pop(stage_file_path.name, None)
        installed_filenames.add(stage_file_path.name)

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


def ensure_luks_key(key_path: Path = LUKS_KEY_PATH):
    if not key_path.parent.exists():
        os.mkdir(key_path.parent, 0o700)

    if not key_path.is_file() or key_path.stat().st_size == 0:
        # Write atomically, so an interrupted run never leaves an empty keyfile
        tmp_path = key_path.with_name(f"{key_path.name}.tmp")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, os.urandom(4096))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.rename(tmp_path, key_path)
        print(f"Generated LUKS key '{key_path}'.")


def check_luks_key_enrolled(disk: Path, key_path: Path = LUKS_KEY_PATH) -> bool:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksOpen", "--test-passphrase", "--key-file", key_path, disk],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode == 0:
        return True
    if result.returncode != 2:
        sys.stderr.buffer.write(result.stderr)
        print(f"Error: failed to open device '{disk}'", file=sys.stderr)
    return False


def enroll_tpm2(disks: list[Path], only_key=False) -> dict[Path, bool]:
    """Enrolls the TPM2 and returns for each disk whether it was unlocked with
    the LUKS keyfile (otherwise systemd-cryptenroll asked for a passphrase)."""
    if not CONF_TPM2_PCRS and not CONF_TPM2_PCRS_SIGNED:
        print("Error: no PCRs configured for TPM2 enrollment", file=sys.stderr)
        os._exit(1)

    unlocked = {}
    success = True

    for disk in disks:
        if not disk.exists():
            print(f"Error: device '{disk}' does not exist.", file=sys.stderr)
            success = False
            continue

        # Replace earlier TPM2 enrollments, which may be bound to other PCRs
        args = [
            SYSTEMD_CRYPTENROLL_BIN,
            "--tpm2-device=auto",
            "--wipe-slot=tpm2",
        ]
        if CONF_TPM2_PCRS:
            args.append(f"--tpm2-pcrs={CONF_TPM2_PCRS}")
        if CONF_TPM2_PCRS_SIGNED:
            args.append(f"--tpm2-public-key={PCR_PUB_PATH}")
            args.append(f"--tpm2-public-key-pcrs={CONF_TPM2_PCRS_SIGNED}")

        with_key = check_luks_key_enrolled(disk)
        if with_key:
            args.append(f"--unlock-key-file={LUKS_KEY_PATH}")
        elif only_key:
            print(f"Error: Cannot unlock device '{disk}'", file=sys.stderr)
            success = False
            continue

        args.append(disk)

        # Without the keyfile, systemd-cryptenroll asks for the passphrase on
        # the terminal, so it must inherit stdin/stdout/stderr
        print(f"Enrolling TPM2 for '{disk}'...")
        result = subprocess.run(args, stdout=sys.stdout, stderr=sys.stderr)
        if result.returncode != 0:
            print(f"Error: failed to enroll TPM2 for device '{disk}'", file=sys.stderr)
            success = False
            continue
        unlocked[disk] = with_key

    if not success:
        os._exit(1)

    return unlocked


def get_systemd_version() -> int:
    result = subprocess.run(
        [SYSTEMCTL_BIN, "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    match = re.match(r"systemd (\d+)", result.stdout.decode())
    return int(match.group(1)) if match else 0


def get_crypt_mapping_name(disk: Path, uuid: str) -> str:
    """Name of the dm-crypt mapping of an opened disk. Not opened, the initrd
    names it luks-<uuid> (rd.luks.uuid=)."""
    result = subprocess.run(
        [LSBLK_BIN, "--json", "--paths", "-o", "NAME,TYPE", disk],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode == 0:
        for device in json.loads(result.stdout)["blockdevices"]:
            for child in device.get("children", []):
                if child["type"] == "crypt":
                    return Path(child["name"]).name
    return f"luks-{uuid}"


def get_luks_uuid(disk: Path) -> str:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksUUID", disk],
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to read LUKS UUID of '{disk}'", file=sys.stderr)
        os._exit(1)
    return result.stdout.decode().strip()


def get_volume_key_id(disk: Path, with_key: bool) -> str:
    """Computes the value of systemd-cryptsetup's fixate-volume-key= option:
    HMAC-SHA256 keyed with the volume key over "cryptsetup:<name>:<uuid>", as
    cryptsetup_get_volume_key_id() in systemd's src/shared/cryptsetup-util.c.
    It is also what tpm2-measure-pcr=yes extends into PCR 15."""
    uuid = get_luks_uuid(disk)
    name = get_crypt_mapping_name(disk, uuid)

    # systemd escapes the name with xescape(name, ":")
    escaped_name = "".join(
        f"\\x{ord(c):02x}" if c in ":\\" or not 0x20 <= ord(c) < 0x7f else c
        for c in name
    )

    # Dump the volume key to a file on tmpfs, readable only by root
    with tempfile.TemporaryDirectory(dir="/run") as tmp_dir:
        volume_key_path = Path(tmp_dir) / "volume.key"
        args = [
            CRYPTSETUP_BIN, "luksDump", "--dump-volume-key", "--batch-mode",
            "--volume-key-file", volume_key_path,
        ]
        if with_key:
            args += ["--key-file", LUKS_KEY_PATH]
        else:
            # cryptsetup asks for the passphrase on the terminal
            print(f"Reading the volume key of '{disk}' to pin it...")
        args.append(disk)

        result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=sys.stderr)
        if result.returncode != 0:
            print(f"Error: failed to read the volume key of '{disk}'", file=sys.stderr)
            os._exit(1)
        volume_key = volume_key_path.read_bytes()

    return hmac.new(volume_key, f"cryptsetup:{escaped_name}:{uuid}".encode(), hashlib.sha256).hexdigest()


def ensure_luks_kargs(measure_pcr: bool, volume_key_ids: dict[str, str]):
    """Sets the rd.luks.options= kernel arguments for TPM2-unlocked volumes.

    With measure_pcr, adds tpm2-measure-pcr=yes to every rd.luks.options=
    (adding a global one if there is none), so systemd-cryptsetup measures the
    volume keys into PCR 15 in the initrd.

    volume_key_ids maps LUKS UUIDs to fixate-volume-key= values. These pin the
    volume: systemd-cryptsetup refuses to activate a volume with the same UUID
    but a different volume key. They need per-volume options
    (rd.luks.options=<uuid>=...), which replace the global ones for that
    volume, so the global options are copied into them.
    """
    result = subprocess.run(
        [RPM_OSTREE_BIN, "kargs"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
        print("Error: failed to read kernel arguments", file=sys.stderr)
        os._exit(1)

    global_karg = None
    global_options = ["tpm2-device=auto"]
    volume_kargs = {}  # UUID -> (karg, UUID as written, options)
    for karg in result.stdout.decode().split():
        if not karg.startswith("rd.luks.options="):
            continue
        value = karg.removeprefix("rd.luks.options=")

        # Options for a single volume are given as <uuid>=<options>
        uuid, _, options = value.partition("=")
        if re.fullmatch(r"(luks-)?[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", uuid):
            volume_kargs[uuid.removeprefix("luks-").lower()] = (karg, uuid, [o for o in options.split(",") if o])
        else:
            global_karg = karg
            global_options = [o for o in value.split(",") if o]

    def with_options(options: list[str], volume_key_id: str | None = None) -> str:
        if measure_pcr:
            options = [o for o in options if not o.startswith("tpm2-measure-pcr=")] + ["tpm2-measure-pcr=yes"]
        if volume_key_id:
            options = [o for o in options if not o.startswith("fixate-volume-key=")] + [f"fixate-volume-key={volume_key_id}"]
        return ",".join(options)

    wanted = []  # (current karg or None, wanted karg)
    if global_karg or measure_pcr:
        wanted.append((global_karg, f"rd.luks.options={with_options(global_options)}"))
    for uuid, (karg, written_uuid, options) in volume_kargs.items():
        wanted.append((karg, f"rd.luks.options={written_uuid}={with_options(options, volume_key_ids.get(uuid))}"))
    for uuid, volume_key_id in volume_key_ids.items():
        if uuid not in volume_kargs:
            wanted.append((None, f"rd.luks.options={uuid}={with_options(global_options, volume_key_id)}"))

    changes = []
    for current, new in wanted:
        if current == new:
            continue
        if current:
            changes.append(f"--delete={current}")
        changes.append(f"--append={new}")

    if not changes:
        print("Skipped kernel arguments (already up to date).")
        return

    print("Updating rd.luks.options= kernel arguments...")
    result = subprocess.run(
        [RPM_OSTREE_BIN, "kargs", *changes],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print("Error: failed to update kernel arguments", file=sys.stderr)
        os._exit(1)
    print("Reboot to apply the kernel arguments; the UKIs are rebuilt at shutdown.")


def ensure_luks_key_enrolled(disks: list[Path], key_path: Path = LUKS_KEY_PATH):
    success = True

    for disk in disks:
        print(f"Checking device '{disk}'...")
        if not disk.exists():
            print(f"Error: device '{disk}' does not exist.", file=sys.stderr)
            success = False
            continue

        if check_luks_key_enrolled(disk, key_path):
            print(f"Skipping '{disk}' (already enrolled)")
            continue

        # cryptsetup asks for an existing passphrase on the terminal
        print(f"Adding keyfile to '{disk}'...")
        result = subprocess.run(
            [CRYPTSETUP_BIN, "luksAddKey", disk, key_path],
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


def get_mount_source(path: Path) -> str | None:
    result = subprocess.run(
        [FINDMNT_BIN, "-nvo", "SOURCE", path],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode().strip() or None


def get_crypt_backing_device(name: str) -> str | None:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "status", name],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    for line in result.stdout.decode().splitlines():
        key, _, value = line.strip().partition(":")
        if key == "device":
            return value.strip()
    return None


def get_block_device_types(device: str) -> list[str]:
    result = subprocess.run(
        [LSBLK_BIN, "-dno", "TYPE", device],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return result.stdout.decode().split()


def get_root_source() -> str | None:
    return get_mount_source(Path("/sysroot")) or get_mount_source(Path("/"))


def get_root_luks_devices() -> list[Path]:
    """Finds the LUKS volumes the root filesystem is stored on, by following
    its device stack (e.g. LVM) down to the dm-crypt mappings."""
    root_source = get_root_source()
    if not root_source:
        return []

    # With --inverse, the children of a device are the devices it is built on
    result = subprocess.run(
        [LSBLK_BIN, "--json", "--inverse", "--paths", "-o", "NAME,TYPE", root_source],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return []

    devices = []
    nodes = json.loads(result.stdout)["blockdevices"]
    while nodes:
        node = nodes.pop(0)
        children = node.get("children", [])
        if node["type"] == "crypt":
            for child in children:
                if Path(child["name"]) not in devices:
                    devices.append(Path(child["name"]))
        nodes.extend(children)
    return devices


def get_tpm2_disks() -> list[Path]:
    if CONF_TPM2_DISKS:
        return CONF_TPM2_DISKS

    disks = get_root_luks_devices()
    if not disks:
        print("Error: cannot find the LUKS volume of the root filesystem, set Disks= in [TPM2] of /etc/sdbootupd.conf", file=sys.stderr)
        os._exit(1)
    return disks


def check_encrypt_boot_requirements():
    if not Path("/run/ostree-booted").exists():
        print("Error: system does not appear to be using ostree", file=sys.stderr)
        os._exit(1)

    fips_path = Path("/proc/sys/crypto/fips_enabled")
    if fips_path.exists() and fips_path.read_text().strip() == "1":
        print("Error: FIPS mode is enabled; its initrd reads /boot, which won't work once it's encrypted", file=sys.stderr)
        os._exit(1)

    if Path("/run/ostree/staged-deployment").exists():
        print("Error: there is a staged deployment; reboot first or drop it with 'rpm-ostree cleanup --pending'", file=sys.stderr)
        os._exit(1)

    if not get_root_luks_devices():
        print(f"Error: the root filesystem ({get_root_source()}) is not encrypted; the keyfile would be stored in plain text", file=sys.stderr)
        os._exit(1)


def find_boot_device() -> str | None:
    source = get_mount_source(CONF_BOOT_PATH)
    if source:
        if get_block_device_types(source) == ["crypt"]:
            return get_crypt_backing_device(source)
        return source

    # /boot is not mounted when an earlier run was interrupted
    if CRYPTTAB_PATH.is_file():
        for line in CRYPTTAB_PATH.read_text().splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] == BOOT_CRYPT_NAME and fields[1].startswith("UUID="):
                result = subprocess.run(
                    [BLKID_BIN, "-U", fields[1].removeprefix("UUID=")],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                return result.stdout.decode().strip() or None

    return None


def check_boot_device(boot_device: str):
    if get_block_device_types(boot_device) != ["part"]:
        print(f"Error: '{boot_device}' is not a partition", file=sys.stderr)
        os._exit(1)

    esp_source = get_mount_source(CONF_BOOT_ESP_PATH)
    if esp_source and os.path.realpath(esp_source) == os.path.realpath(boot_device):
        print(f"Error: '{boot_device}' is the EFI system partition", file=sys.stderr)
        os._exit(1)

    result = subprocess.run(
        [LSBLK_BIN, "-nslpo", "NAME", get_root_source()],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if os.path.realpath(boot_device) in result.stdout.decode().split():
        print(f"Error: '{boot_device}' holds the root filesystem", file=sys.stderr)
        os._exit(1)


def set_rpm_ostreed_masked(masked: bool):
    # rpm-ostreed must not touch /boot while it is backed up and restored
    result = subprocess.run(
        [SYSTEMCTL_BIN, "is-enabled", "rpm-ostreed.service"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if (result.stdout.decode().strip() == "masked-runtime") == masked:
        return

    result = subprocess.run(
        [SYSTEMCTL_BIN, "mask", "--runtime", "--now", "rpm-ostreed.service"] if masked else
        [SYSTEMCTL_BIN, "unmask", "--runtime", "rpm-ostreed.service"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
        print(f"Error: failed to {'mask' if masked else 'unmask'} rpm-ostreed", file=sys.stderr)
        os._exit(1)
    print("Stopped rpm-ostreed until /boot is restored. If this command fails, it stays stopped until it succeeds or you reboot."
          if masked else "Allowed rpm-ostreed again.")


def mount(path: Path, device: str | None = None):
    if os.path.ismount(path):
        return
    result = subprocess.run(
        [MOUNT_BIN, *([device] if device else []), path],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to mount '{path}'", file=sys.stderr)
        os._exit(1)


def unmount(path: Path):
    """Unmounts by stopping the mount unit, so systemd also stops the units
    that need the mount (e.g. sdbootupd-update.service) first."""
    if not os.path.ismount(path):
        return
    result = subprocess.run(
        [SYSTEMD_ESCAPE_BIN, "--path", "--suffix=mount", path],
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to get the mount unit of '{path}'", file=sys.stderr)
        os._exit(1)
    result = subprocess.run(
        [SYSTEMCTL_BIN, "stop", result.stdout.decode().strip()],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to unmount '{path}'", file=sys.stderr)
        os._exit(1)


def fsync_path(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_boot_luks_formatted(boot_device: str, assume_yes: bool):
    is_luks = subprocess.run(
        [CRYPTSETUP_BIN, "isLuks", boot_device],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0

    if is_luks:
        print(f"Skipped formatting '{boot_device}' (already a LUKS volume).")
        return

    if not assume_yes:
        print(f"""This command will ERASE and encrypt the partition '{boot_device}'.
Its contents are backed up to '{BOOT_BACKUP_PATH}' first and restored
afterwards.""")
        response = input("\nType 'yes' in all caps to continue: ")
        if response != "YES":
            print("Aborting.")
            os._exit(0)

    set_rpm_ostreed_masked(True)

    # Mount the plain partition, in case an earlier run unmounted it already
    mount(CONF_BOOT_PATH, boot_device)
    unmount(CONF_BOOT_ESP_PATH)

    # The plain partition is still intact, so a backup from an earlier run can
    # safely be replaced. Write it atomically: if the backup exists, it's
    # complete.
    print(f"Backing up '{CONF_BOOT_PATH}' to '{BOOT_BACKUP_PATH}'...")
    backup_partial_path = BOOT_BACKUP_PATH.with_name(f"{BOOT_BACKUP_PATH.name}.partial")
    result = subprocess.run(
        [TAR_BIN, "--create", "--file", backup_partial_path, *TAR_OPTS, "-C", CONF_BOOT_PATH, "."],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to back up '{CONF_BOOT_PATH}'", file=sys.stderr)
        os._exit(1)
    fsync_path(backup_partial_path)
    os.rename(backup_partial_path, BOOT_BACKUP_PATH)
    fsync_path(BOOT_BACKUP_PATH.parent)

    unmount(CONF_BOOT_PATH)

    print(f"Encrypting '{boot_device}'...")
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksFormat", "--batch-mode", "--type", "luks2", "--key-file", BOOT_KEY_PATH, boot_device],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to encrypt '{boot_device}'", file=sys.stderr)
        os._exit(1)


def ensure_boot_recovery_passphrase(boot_device: str):
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksDump", "--dump-json-metadata", boot_device],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
        print(f"Error: failed to read LUKS header of '{boot_device}'", file=sys.stderr)
        os._exit(1)

    if len(json.loads(result.stdout)["keyslots"]) > 1:
        print(f"Skipped recovery passphrase for '{boot_device}' (already added).")
        return

    print(f"Adding a recovery passphrase to '{boot_device}'...")
    print("Use it to unlock /boot when the keyfile is not available. Store it safely.")
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksAddKey", "--key-file", BOOT_KEY_PATH, boot_device],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to add recovery passphrase to '{boot_device}'", file=sys.stderr)
        os._exit(1)


def ensure_boot_open(boot_device: str):
    if BOOT_MAPPER_PATH.exists():
        backing_device = get_crypt_backing_device(BOOT_CRYPT_NAME)
        if not backing_device or os.path.realpath(backing_device) != os.path.realpath(boot_device):
            print(f"Error: '{BOOT_MAPPER_PATH}' is open, but for '{backing_device}' instead of '{boot_device}'", file=sys.stderr)
            os._exit(1)
        return

    result = subprocess.run(
        [CRYPTSETUP_BIN, "open", "--key-file", BOOT_KEY_PATH, boot_device, BOOT_CRYPT_NAME],
        stdout=sys.stdout,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to open '{boot_device}'", file=sys.stderr)
        os._exit(1)
    print(f"Opened '{boot_device}' as '{BOOT_MAPPER_PATH}'.")


def ensure_table_entry(path: Path, key_index: int, key: str, entry: str, mode: int) -> bool:
    """Puts entry in place of the first line of a crypttab/fstab-like file whose
    field key_index equals key (removing further ones), or appends it."""
    lines = path.read_text().splitlines() if path.exists() else []
    new_lines = []
    found = False
    for line in lines:
        fields = line.split()
        if len(fields) > key_index and not fields[0].startswith("#") and fields[key_index] == key:
            if not found:
                new_lines.append(entry)
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(entry)

    if new_lines == lines:
        print(f"Skipped '{path}' (already up to date).")
        return False

    # Replace atomically, keeping the file mode
    tmp_path = path.with_name(f"{path.name}.new")
    tmp_path.write_text("\n".join(new_lines) + "\n")
    os.chmod(tmp_path, path.stat().st_mode & 0o7777 if path.exists() else mode)
    fsync_path(tmp_path)
    os.rename(tmp_path, path)
    print(f"Updated '{path}'.")
    return True


def ensure_boot_crypttab(boot_device: str) -> bool:
    result = subprocess.run(
        [CRYPTSETUP_BIN, "luksUUID", boot_device],
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
    )
    if result.returncode != 0:
        print(f"Error: failed to read LUKS UUID of '{boot_device}'", file=sys.stderr)
        os._exit(1)
    uuid = result.stdout.decode().strip()

    return ensure_table_entry(
        CRYPTTAB_PATH, 0, BOOT_CRYPT_NAME,
        f"{BOOT_CRYPT_NAME} UUID={uuid} {BOOT_KEY_PATH} luks",
        0o600,
    )


def ensure_boot_fstab() -> bool:
    result = subprocess.run(
        [BLKID_BIN, "-o", "value", "-s", "UUID", BOOT_MAPPER_PATH],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    fs_uuid = result.stdout.decode().strip()
    if result.returncode != 0 or not fs_uuid:
        print(f"Error: failed to read the file system UUID of '{BOOT_MAPPER_PATH}'", file=sys.stderr)
        os._exit(1)

    # Keep the mount options, dump and pass fields of an existing entry
    fields = ["defaults", "1", "2"]
    for line in FSTAB_PATH.read_text().splitlines():
        entry = line.split()
        if len(entry) > 1 and not entry[0].startswith("#") and entry[1] == str(CONF_BOOT_PATH):
            fields = entry[3:6] + fields[len(entry[3:6]):]
            break

    # /boot must be mounted read-write
    options = [o for o in fields[0].split(",") if o not in ("ro", "rw")] + ["rw"]

    return ensure_table_entry(
        FSTAB_PATH, 1, str(CONF_BOOT_PATH),
        f"UUID={fs_uuid} {CONF_BOOT_PATH} {BOOT_FSTYPE} {','.join(options)} {fields[1]} {fields[2]}",
        0o644,
    )


def restore_boot_backup():
    if not BOOT_BACKUP_PATH.exists():
        has_filesystem = subprocess.run(
            [BLKID_BIN, "-o", "value", "-s", "TYPE", BOOT_MAPPER_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode == 0
        if not has_filesystem:
            print(f"Error: '{BOOT_MAPPER_PATH}' has no file system and there is no backup at '{BOOT_BACKUP_PATH}'", file=sys.stderr)
            os._exit(1)
        print("Skipped restoring /boot (no backup).")
        return

    # The backup is authoritative: whatever is on the encrypted volume comes
    # from an unfinished earlier run, so start over with a fresh file system.
    set_rpm_ostreed_masked(True)
    unmount(CONF_BOOT_ESP_PATH)
    unmount(CONF_BOOT_PATH)

    print(f"Creating {BOOT_FSTYPE} file system on '{BOOT_MAPPER_PATH}'...")
    for args in (
        [WIPEFS_BIN, "--all", "--quiet", BOOT_MAPPER_PATH],
        [MKFS_BIN, "-q", "-L", BOOT_CRYPT_NAME, BOOT_MAPPER_PATH],
    ):
        result = subprocess.run(args, stdout=sys.stdout, stderr=sys.stderr)
        if result.returncode != 0:
            print(f"Error: failed to create file system on '{BOOT_MAPPER_PATH}'", file=sys.stderr)
            os._exit(1)

    mount(CONF_BOOT_PATH, str(BOOT_MAPPER_PATH))

    if os.statvfs(CONF_BOOT_PATH).f_flag & os.ST_RDONLY:
        print(f"Error: '{CONF_BOOT_PATH}' is mounted read-only, cannot restore the backup", file=sys.stderr)
        os._exit(1)

    print(f"Restoring '{CONF_BOOT_PATH}' from '{BOOT_BACKUP_PATH}'...")
    for args in (
        [TAR_BIN, "--extract", "--file", BOOT_BACKUP_PATH, *TAR_OPTS, "-C", CONF_BOOT_PATH],
        [RESTORECON_BIN, "-R", CONF_BOOT_PATH],
    ):
        result = subprocess.run(args, stdout=sys.stdout, stderr=sys.stderr)
        if result.returncode != 0:
            print(f"Error: failed to restore '{CONF_BOOT_PATH}'", file=sys.stderr)
            os._exit(1)
    os.sync()

    BOOT_BACKUP_PATH.unlink()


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

    # Never write UKIs into the mount point directories on the root or /boot
    # file system (e.g. when the ESP is already unmounted at shutdown)
    for path in (CONF_BOOT_PATH, CONF_BOOT_ESP_PATH):
        if not os.path.ismount(path):
            print(f"Error: '{path}' is not mounted", file=sys.stderr)
            os._exit(1)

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

    # PCR 15 only protects anything if the initrd measures the volume key into
    # it right after unlocking
    pcrs = {pcr.split(":")[0] for pcr in CONF_TPM2_PCRS.split("+")}
    measure_pcr = "15" in pcrs

    ensure_pcr_key()
    unlocked = enroll_tpm2(get_tpm2_disks(), args.key_only)

    # The auto-enroll service (--key-only) runs at boot and must not stage
    # deployments, so it only warns
    if args.key_only:
        if measure_pcr and "tpm2-measure-pcr=yes" not in Path("/proc/cmdline").read_text():
            print("Warning: PCR 15 is bound, but 'tpm2-measure-pcr=yes' is not on the kernel command line", file=sys.stderr)
        return

    # Pin the volumes by their volume key (fixate-volume-key=, systemd 260+)
    volume_key_ids = {}
    if get_systemd_version() >= 260:
        for disk, with_key in unlocked.items():
            volume_key_ids[get_luks_uuid(disk).lower()] = get_volume_key_id(disk, with_key)
    else:
        print("Warning: systemd is older than 260, not pinning the volume keys (fixate-volume-key=)", file=sys.stderr)

    ensure_luks_kargs(measure_pcr, volume_key_ids)


def cmd_enable_tpm2_autoenroll(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    if not CONF_TPM2_ENABLED:
        print("Error: TPM2 support is disabled in configuration", file=sys.stderr)
        os._exit(1)

    disks = get_tpm2_disks()

    print(f"""This command will add the keyfile '{LUKS_KEY_PATH}'
to all disks listed below. Be aware that anyone with root access on
your system will be able to use this keyfile to unlock these disks
now and in the future.\n\nAffected disks:""")

    for disk in disks:
        print(f"  {disk}")

    response = input("\nType 'yes' in all caps to continue: ")
    if response != "YES":
        print("Aborting.")
        os._exit(0)

    ensure_luks_key()
    ensure_luks_key_enrolled(disks)
    set_systemd_tpm2_autoenroll_service_enabled(True)


def cmd_disable_tpm2_autoenroll(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    set_systemd_tpm2_autoenroll_service_enabled(False)

    if LUKS_KEY_PATH.exists():
        response = input("Remove LUKS key from disks? (Y/n): ")
        if response.lower() in ("y", "yes", ""):
            ensure_luks_key_removed(get_tpm2_disks())
        response = input("Remove LUKS keyfile? (Y/n): ")
        if response.lower() in ("y", "yes", ""):
            if LUKS_KEY_PATH.exists():
                LUKS_KEY_PATH.unlink()


def cmd_encrypt_boot(args):
    if os.geteuid() != 0:
        print("Error: root privileges required", file=sys.stderr)
        os._exit(1)

    check_encrypt_boot_requirements()

    boot_device = args.device or find_boot_device()
    if not boot_device:
        print("Error: cannot find the /boot partition, pass it with --device", file=sys.stderr)
        os._exit(1)
    check_boot_device(boot_device)
    print(f"Using '{boot_device}' as /boot partition.")

    ensure_luks_key(BOOT_KEY_PATH)
    ensure_boot_luks_formatted(boot_device, args.yes)
    ensure_luks_key_enrolled([Path(boot_device)], BOOT_KEY_PATH)
    ensure_boot_recovery_passphrase(boot_device)
    ensure_boot_open(boot_device)
    crypttab_changed = ensure_boot_crypttab(boot_device)
    restore_boot_backup()
    # After the restore, which creates the file system and so its UUID
    fstab_changed = ensure_boot_fstab()
    if crypttab_changed or fstab_changed:
        subprocess.run([SYSTEMCTL_BIN, "daemon-reload"], stdout=sys.stdout, stderr=sys.stderr)

    boot_source = get_mount_source(CONF_BOOT_PATH)
    if boot_source and os.path.realpath(boot_source) != os.path.realpath(BOOT_MAPPER_PATH):
        print(f"Error: '{CONF_BOOT_PATH}' is mounted from '{boot_source}' instead of '{BOOT_MAPPER_PATH}'", file=sys.stderr)
        os._exit(1)
    mount(CONF_BOOT_PATH)
    mount(CONF_BOOT_ESP_PATH)
    set_rpm_ostreed_masked(False)

    # Unmounting /boot stopped sdbootupd-update.service, which needs it; start
    # it again so the UKIs are still updated at shutdown
    result = subprocess.run(
        [SYSTEMCTL_BIN, "is-enabled", "sdbootupd-update.service"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.stdout.decode().strip() == "enabled":
        subprocess.run([SYSTEMCTL_BIN, "start", "sdbootupd-update.service"], stdout=sys.stdout, stderr=sys.stderr)

    print(f"Encrypted /boot, it is unlocked with keyfile '{BOOT_KEY_PATH}'.")


def main():
    parser = argparse.ArgumentParser(
        description="bootupd replacement for Fedora Atomic Desktops using systemd-boot with UKI and Secure Boot",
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

    p_encrypt_boot = subparsers.add_parser("encrypt-boot", help="Encrypt the /boot partition with LUKS2 and unlock it with a keyfile")
    p_encrypt_boot.add_argument("--device", help="The /boot partition (default: detected from the mounts, /etc/crypttab or /etc/fstab)")
    p_encrypt_boot.add_argument("--yes", action="store_true", help="Don't ask before encrypting the partition")
    p_encrypt_boot.set_defaults(func=cmd_encrypt_boot)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
