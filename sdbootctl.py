#!/usr/bin/env python3

import argparse
import os
import shutil
import subprocess
import sys
import configparser
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

config = configparser.ConfigParser(
    comment_prefixes=('#'),
    delimiters=('='),
    allow_no_value=False,
    interpolation=None
)
config.optionxform = str
config.read("/etc/sbbootupd.conf")

CONF_BOOT_PATH = Path(config.get("Boot", "Path", fallback="/boot"))
CONF_BOOT_ESP_PATH = Path(config.get("Boot", "ESPPath", fallback="/boot/efi"))
CONF_BOOT_PCR_BANKS = config.get("Boot", "PCRBanks", fallback="sha256")

VAR_PATH = Path("/var/lib/sbbootupd")
SB_KEY_PATH = VAR_PATH / "sb.key"
SB_CRT_PATH = VAR_PATH / "sb.crt"
PCR_KEY_PATH = VAR_PATH / "pcr.key"
PCR_PUB_PATH = VAR_PATH / "pcr.pub"

UKIFY_BIN = Path("/usr/bin/ukify")
BOOTCTL_BIN = Path("/usr/bin/bootctl")
SYSTEMD_SBSIGN_BIN = Path("/usr/bin/systemd-sbsign")
OSTREE_BIN = Path("/usr/bin/ostree")

SYSTEMD_BOOT_EFI_PATH = Path("/usr/lib/systemd/boot/efi")
SYSTEMD_BOOT_EFI_FILENAME = "systemd-bootx64.efi"
DEFAULT_BOOT_EFI_FILENAME = "BOOTX64.EFI"

STAGE_LINK = VAR_PATH / "stage"

BUF_SIZE = 65536


@dataclass
class BLSEntry:
    title: str = ""
    version: str = ""
    linux: str = ""
    initrd: list[str] = field(default_factory=list)
    options: str = ""
    name: str = ""  # Name of file (without '.conf' suffix)
    hash: str = ""  # SHA-256 hash of (full) file contents

    def generate_ukify_config(self) -> str:
        config = "[UKI]\n"
        if self.linux:
            config += f"Linux={CONF_BOOT_PATH / self.linux}\n"
        if self.initrd:
            config += f"Initrd={' '.join(str(CONF_BOOT_PATH / i) for i in self.initrd)}\n"
        if self.options:
            params = dict(part.split("=", 1) if "=" in part else (part, True) for part in self.options.split())
            config += f"Cmdline={self.options}\n"
            config += f"OSRelease=@{params.get('ostree')}/etc/os-release\n"
        return config


def parse_bls_entry(path: Path) -> BLSEntry:
    raw = path.read_text()

    config = configparser.RawConfigParser(
        comment_prefixes=("#"),
        delimiters=(" "),
        strict=False
    )
    config.optionxform = str
    config.read_string("[entry]\n" + raw)

    return BLSEntry(
        title=config.get("entry", "title", fallback=""),
        version=config.get("entry", "version", fallback=""),
        linux=config.get("entry", "linux", fallback=""),
        initrd=[v for v in config.get("entry", "initrd", fallback="").split() if v],
        options=config.get("entry", "options", fallback=""),
        name=path.stem,
        hash=hashlib.sha256(raw.encode()).hexdigest()
    )


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        while True:
            data = f.read(BUF_SIZE)
            if not data:
                break
            h.update(data)
    return h.hexdigest()


def ensure_keys():
    if not SB_KEY_PATH.is_file():
        if SB_CRT_PATH.exists():
            SB_CRT_PATH.unlink()
        print("Generating secure boot key...")
        if subprocess.run(
            [
                UKIFY_BIN, "genkey",
                "--secureboot-private-key", SB_KEY_PATH,
                "--secureboot-certificate", SB_CRT_PATH,
            ],
            stdout=subprocess.DEVNULL,
            stderr=sys.stderr,
        ).returncode != 0:
            print("Error: failed to generate secure boot keys", file=sys.stderr)
            os._exit(1)

    if not PCR_KEY_PATH.is_file():
        if PCR_PUB_PATH.exists():
            PCR_PUB_PATH.unlink()
        print("Generating PCR key...")
        if subprocess.run(
            [
                UKIFY_BIN, "genkey",
                "--pcr-private-key", PCR_KEY_PATH,
                "--pcr-public-key", PCR_PUB_PATH,
            ],
            stdout=subprocess.DEVNULL,
            stderr=sys.stderr,
        ).returncode != 0:
            print("Error: failed to generate PCR keys", file=sys.stderr)
            os._exit(1)


def ensure_systemd_boot():
    upstream_file_path = SYSTEMD_BOOT_EFI_PATH / SYSTEMD_BOOT_EFI_FILENAME
    upstream_hash = sha256(upstream_file_path)
    current_file_path = VAR_PATH / SYSTEMD_BOOT_EFI_FILENAME
    current_upstream_hash_path = VAR_PATH / f"{SYSTEMD_BOOT_EFI_FILENAME}.upstream.checksum"
    current_upstream_hash = current_upstream_hash_path.read_text()

    if upstream_hash != current_upstream_hash:
        print("Signing upstream systemd-boot...")
        if subprocess.run(
            [
                SYSTEMD_SBSIGN_BIN, "sign",
                "--private-key", SB_KEY_PATH,
                "--certificate", SB_CRT_PATH,
                "--output", current_file_path,
                upstream_file_path,
            ],
            stdout=subprocess.DEVNULL,
            stderr=sys.stderr,
        ).returncode != 0:
            print(f"Error: failed to sign '{SYSTEMD_BOOT_EFI_FILENAME}'", file=sys.stderr)
            os._exit(1)

        current_upstream_hash_path.write_text(sha256(upstream_file_path))

    is_installed = subprocess.run(
        [BOOTCTL_BIN, "is-installed"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0

    if not is_installed:
        print("Installing systemd-boot on ESP...")
        if subprocess.run(
            [
                BOOTCTL_BIN, "install",
                "--secure-boot-auto-enroll", "yes",
                "--private-key", SB_KEY_PATH,
                "--certificate", SB_CRT_PATH,
            ],
            stdout=subprocess.DEVNULL,
            stderr=sys.stderr,
        ).returncode != 0:
            print("Error: failed to install systemd-boot", file=sys.stderr)
            os._exit(1)

    current_hash = sha256(current_file_path)
    esp_systemd_file_path = CONF_BOOT_ESP_PATH / "EFI/systemd" / SYSTEMD_BOOT_EFI_FILENAME
    esp_default_file_path = CONF_BOOT_ESP_PATH / "EFI/BOOT" / DEFAULT_BOOT_EFI_FILENAME
    try:
        print("Copying signed systemd-boot to ESP...")
        if not esp_systemd_file_path.exists() or current_hash != sha256(esp_systemd_file_path):
            shutil.copy(current_file_path, esp_systemd_file_path)
        if not esp_default_file_path.exists() or current_hash != sha256(esp_default_file_path):
            shutil.copy(current_file_path, esp_default_file_path)
    except OSError as e:
        print(f"Error: failed to copy signed systemd-boot to ESP: {e}", file=sys.stderr)
        os._exit(1)


def build_stage():
    stage_name = "stage.0"
    if STAGE_LINK.exists():
        stage_target = Path(os.readlink(STAGE_LINK))
        if stage_target.stem == stage_name:
            stage_name = "stage.1"
    stage_path = VAR_PATH / stage_name
    if stage_path.exists():
        shutil.rmtree(stage_path)
    os.mkdir(stage_path, 0o770)

    for entry_path in sorted((CONF_BOOT_PATH / "loader/entries").glob("*")):
        entry = parse_bls_entry(Path(entry_path))
        uki_path = VAR_PATH / "ukis" / entry.hash
        uki_config_path = uki_path / "uki.conf"
        uki_file_path = uki_path / "uki.efi"

        if not uki_path.exists():
            os.mkdir(uki_path, 0o770)

        if not uki_config_path.exists():
            uki_config_path.write_text(entry.generate_ukify_config())

        if not uki_file_path.exists():
            print(f"Generating UKI for '{entry.name}' ({entry.hash})...")
            if subprocess.run(
                [
                    UKIFY_BIN, "build",
                    "--config", uki_config_path,
                    "--signtool", "systemd-sbsign",
                    "--secureboot-private-key", SB_KEY_PATH,
                    "--secureboot-certificate", SB_CRT_PATH,
                    "--sign-kernel",
                    "--pcr-private-key", PCR_KEY_PATH,
                    "--pcr-public-key", PCR_PUB_PATH,
                    "--pcr-banks", CONF_BOOT_PCR_BANKS,
                    "--output", uki_file_path,
                ],
                stdout=subprocess.DEVNULL,
                stderr=sys.stderr,
            ).returncode != 0:
                print(f"Error: failed to generate UKI for '{entry.name}'", file=sys.stderr)
                os._exit(1)

        os.symlink(f"../ukis/{entry.hash}/uki.efi", stage_path / f"{entry.name}.efi")

    stage_new_path = VAR_PATH / "stage.new"
    if stage_new_path.exists():
        stage_new_path.unlink()
    os.symlink(stage_name, stage_new_path)
    os.rename(stage_new_path, STAGE_LINK)


def apply_stage():
    stage_files = [f for f in STAGE_LINK.iterdir() if f.is_file()]
    stage_filenames = {f.name for f in stage_files}
    esp_path = CONF_BOOT_ESP_PATH / "EFI/Linux"
    esp_files = [f for f in CONF_BOOT_ESP_PATH.iterdir() if f.is_file()]
    esp_filenames = {f.name for f in esp_files}

    esp_file_hashes = {}
    esp_file_move_hints = {}
    for esp_file_path in esp_files:
        esp_file_hash = sha256(esp_file_path)
        esp_file_hashes[esp_file_path.name] = esp_file_hash
        esp_file_move_hints[esp_file_hash] = esp_file_path.name

    for stage_file_path in stage_files:
        stage_file_hash = sha256(stage_file_path)
        if stage_file_path.name in esp_filenames:
            if stage_file_hash == esp_file_hashes[stage_file_path.name]:
                continue
            print(f"Replacing UKI '{stage_file_path.name}' on ESP...")
        else:
            print(f"Copying UKI '{stage_file_path.name}' to ESP...")

        esp_file_path = esp_path / stage_file_path.name
        if stage_file_hash in esp_file_move_hints:
            if stage_file_path.name in esp_filenames:
                os.unlink(esp_file_path)
            os.rename(esp_path / esp_file_move_hints.pop(stage_file_hash), esp_file_path)
        else:
            shutil.copy(stage_file_path, esp_file_path)

    for esp_file_path in esp_files:
        if esp_file_path.name not in stage_filenames:
            print(f"Removing stale UKI '{esp_file_path.name}' from ESP...")
            esp_file_path.unlink()


def cmd_status(args):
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
        signed_hash = sha256(current_file_path)
        esp_systemd_path = CONF_BOOT_ESP_PATH / "EFI/systemd" / SYSTEMD_BOOT_EFI_FILENAME
        esp_default_path = CONF_BOOT_ESP_PATH / "EFI/BOOT" / DEFAULT_BOOT_EFI_FILENAME
        if sha256(upstream_file_path) != stored_upstream_hash:
            sdboot_status = "needs signing (upstream updated)"
        elif not esp_systemd_path.exists() or not esp_default_path.exists():
            sdboot_status = "needs update (not on ESP)"
        elif sha256(esp_systemd_path) != signed_hash or sha256(esp_default_path) != signed_hash:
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
        uki_file_path = VAR_PATH / "ukis" / entry.hash / "uki.efi"
        esp_uki_path = CONF_BOOT_ESP_PATH / "EFI/Linux" / f"{entry.name}.efi"

        if not uki_file_path.exists():
            uki_status = "not built"
        elif not esp_uki_path.exists():
            uki_status = "built, not on ESP"
        elif sha256(uki_file_path) != sha256(esp_uki_path):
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
        os.mkdir(VAR_PATH, 0o700)
    except FileExistsError:
        pass

    result = subprocess.run(
        [OSTREE_BIN, "config", "get", "sysroot.bootloader"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        print("Error: system does not appear to be using ostree", file=sys.stderr)
        os._exit(1)

    if result.stdout.decode().strip() != "none":
        if subprocess.run(
            [OSTREE_BIN, "config", "set", "sysroot.bootloader", "none"],
            stdout=subprocess.DEVNULL,
            stderr=sys.stderr,
        ).returncode != 0:
            print("Error: failed to set ostree sysroot.bootloader=none", file=sys.stderr)
            os._exit(1)

    ensure_keys()
    ensure_systemd_boot()
    build_stage()
    apply_stage()


def main():
    parser = argparse.ArgumentParser(
        description="Drop-in bootupd replacement for Fedora Atomic Desktops using systemd-boot with UKI and Secure Boot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    subparsers.required = True

    p_status = subparsers.add_parser("status", help="")
    p_status.set_defaults(func=cmd_status)

    p_update = subparsers.add_parser("update", help="Update the ESP to match the current bootloader entries")
    p_update.set_defaults(func=cmd_update)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
