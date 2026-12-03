%global debug_package %{nil}

Name:           sdbootupd
Version:        0.0.0
Release:        1%{?dist}
Summary:        Drop-in bootupd replacement using systemd-boot with UKI and Secure Boot

License:        Apache-2.0
URL:            https://github.com/gerolf-vent/sdbootupd
Source0:        %{name}-%{version}.tar.gz

ExclusiveArch:  x86_64

Requires:       python3
Requires:       systemd-boot-unsigned
Requires:       systemd-ukify
Requires:       systemd

Obsoletes:      bootupd

%description
sdbootupd is a drop-in replacement for bootupd for Fedora Atomic Desktops.
It manages systemd-boot installation and Unified Kernel Images (UKIs) with
Secure Boot signing support, using ukify and systemd-sbsign.

%prep
%autosetup

%build

%install
install -D -m 0755 sdbootupctl.py %{buildroot}%{_bindir}/sdbootupctl
ln -s sdbootupctl %{buildroot}%{_bindir}/sdbootupd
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
%systemd_postun_with_restart sdbootupd-update.service

%files
%license LICENSE
%{_bindir}/sdbootupd
%{_bindir}/sdbootupctl
%{_unitdir}/sdbootupd-update.service
%{_unitdir}/sdbootupd-cleanup.service
%{_unitdir}/sdbootupd-tpm2-autoenroll.service
%{_prefix}/lib/systemd/system-preset/90-sdbootupd.preset

%changelog
* Sun Jun 07 2026 Gerolf Vent <dev@gerolfvent.de> - 0.1.0-1
- Initial package
