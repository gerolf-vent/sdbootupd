%global debug_package %{nil}

Name:           sdbootupd
# Set by the Makefile: make VERSION=x.y.z rpm
Version:        %{?pkg_version}%{!?pkg_version:0.0.0}
Release:        1%{?dist}
Summary:        bootupd replacement using systemd-boot with UKI and Secure Boot

License:        Apache-2.0
URL:            https://github.com/gerolf-vent/sdbootupd
Source0:        %{name}-%{version}.tar.gz

ExclusiveArch:  x86_64

BuildRequires:  systemd-rpm-macros

Requires:       python3
Requires:       systemd
Requires:       systemd-udev
Requires:       systemd-boot-unsigned
Requires:       systemd-ukify
Requires:       ostree
Requires:       rpm-ostree
Requires:       cryptsetup
Requires:       util-linux
Requires:       e2fsprogs
Requires:       tar
Requires:       policycoreutils

Obsoletes:      bootupd < 9999

%description
sdbootupd is a replacement for bootupd for Fedora Atomic Desktops.
It manages systemd-boot installation and Unified Kernel Images (UKIs) with
Secure Boot signing support, using ukify and systemd-sbsign.

%prep
%autosetup
sed -i 's/@VERSION@/%{version}/' sdbootupctl.py

%build

%install
install -D -m 0755 sdbootupctl.py %{buildroot}%{_libexecdir}/sdbootupd
install -d %{buildroot}%{_bindir}
ln -s ../libexec/sdbootupd %{buildroot}%{_bindir}/sdbootupctl
install -D -m 0644 sdbootupd-update.service \
    %{buildroot}%{_unitdir}/sdbootupd-update.service
install -D -m 0644 sdbootupd-cleanup.service \
    %{buildroot}%{_unitdir}/sdbootupd-cleanup.service
install -D -m 0644 sdbootupd-tpm2-autoenroll.service \
    %{buildroot}%{_unitdir}/sdbootupd-tpm2-autoenroll.service
install -D -m 0644 sdbootupd.preset \
    %{buildroot}%{_prefix}/lib/systemd/system-preset/90-sdbootupd.preset

%post
%systemd_post sdbootupd-update.service sdbootupd-cleanup.service sdbootupd-tpm2-autoenroll.service

%preun
%systemd_preun sdbootupd-update.service sdbootupd-cleanup.service sdbootupd-tpm2-autoenroll.service

%postun
%systemd_postun sdbootupd-update.service sdbootupd-cleanup.service sdbootupd-tpm2-autoenroll.service

%files
%license LICENSE
%{_libexecdir}/sdbootupd
%{_bindir}/sdbootupctl
%{_unitdir}/sdbootupd-update.service
%{_unitdir}/sdbootupd-cleanup.service
%{_unitdir}/sdbootupd-tpm2-autoenroll.service
%{_prefix}/lib/systemd/system-preset/90-sdbootupd.preset

%changelog
* Thu Dec 03 2026 Gerolf Vent <dev@gerolfvent.de> - 0.2.0-1
- Add sdbootupd command as alias for sdbootupctl
- Replace ostree-finalize-staged.service drop-in with dedicated
  sdbootupd-update.service that syncs UKIs to the ESP on shutdown
- Add sdbootupd-cleanup.service to remove stale UKI builds after boot
- Add TPM2 disk unlock enrollment (enroll-tpm2) with signed PCR policies
- Add optional TPM2 auto-enrollment via sdbootupd-tpm2-autoenroll.service
- Move config to /etc/sdbootupd.conf and state to /var/lib/sdbootupd
  (previously misspelled sbbootupd); keys now live in keys/ subdirectory
- Add [UKI] options for microcode, splash and PCR banks, and [TPM2] options
- Drop [Boot] Path/ESPPath options (fixed to /boot and /boot/efi)
- Add status, cleanup, enroll-tpm2 and (enable|disable)-tpm2-autoenroll commands
- Rebuild UKIs when configuration or sdbootupd version changes
- Ship systemd preset to enable update and cleanup services by default

* Sun Jun 07 2026 Gerolf Vent <dev@gerolfvent.de> - 0.1.0-1
- Initial package
