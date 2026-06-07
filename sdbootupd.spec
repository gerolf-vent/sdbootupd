%global debug_package %{nil}

Name:           sdbootupd
Version:        0.0.0
Release:        1%{?dist}
Summary:        Drop-in bootupd replacement using systemd-boot with UKI and Secure Boot

License:        Apache-2.0
URL:            https://github.com/gerolf-vent/sdbootupd
Source0:        %{name}-%{version}.tar.gz

ExclusiveArch:  x86_64

%define _bindir /usr/bin
%define _unitdir /usr/lib/systemd/system
%define _defaultlicensedir /usr/share/licenses

Requires:       python3
Requires:       systemd-boot-unsigned
Requires:       systemd-ukify
Requires:       systemd

Obsoletes:      bootupd < 9999

Conflicts:      shim
Conflicts:      shim-x64
Conflicts:      shim-aa64
Conflicts:      shim-ia32
Conflicts:      grub2
Conflicts:      grub2-common
Conflicts:      grub2-pc
Conflicts:      grub2-pc-modules
Conflicts:      grub2-efi-x64
Conflicts:      grub2-efi-x64-modules
Conflicts:      grub2-efi-aa64
Conflicts:      grub2-efi-aa64-modules
Conflicts:      grub2-efi-ia32
Conflicts:      grub2-efi-ia32-modules
Conflicts:      grub2-tools
Conflicts:      grub2-tools-extra
Conflicts:      grub2-tools-minimal

%description
sdbootupd is a drop-in replacement for bootupd for Fedora Atomic Desktops.
It manages systemd-boot installation and Unified Kernel Images (UKIs) with
Secure Boot signing support, using ukify and systemd-sbsign.

%prep
%autosetup

%build

%install
install -D -m 0755 sdbootctl.py %{buildroot}%{_bindir}/sdbootupctl
install -D -m 0644 ostree-finalize-staged.service \
    %{buildroot}%{_unitdir}/ostree-finalize-staged.service.d/sdbootupd.conf

%postun
%systemd_daemon_reload

%files
%license LICENSE
%{_bindir}/sdbootupctl
%{_unitdir}/ostree-finalize-staged.service.d/sdbootupd.conf

%changelog
* Sun Jun 07 2026 Gerolf Vent <anthropic@gerolfvent.de> - 0.1-1
- Initial package
