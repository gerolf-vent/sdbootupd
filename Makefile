NAME    = sdbootupd
VERSION = 0.0.0

TARBALL = $(NAME)-$(VERSION).tar.gz
SOURCES = sdbootupctl.py sdbootupd-update.service sdbootupd-cleanup.service sdbootupd-tpm2-autoenroll.service sdbootupd.preset LICENSE

.PHONY: tarball srpm rpm clean

tarball: $(TARBALL)

$(TARBALL): $(SOURCES)
	tar czf $@ --transform 's|^|$(NAME)-$(VERSION)/|' $^

srpm: $(TARBALL)
	rpmbuild -bs \
	    --define "pkg_version $(VERSION)" \
	    --define "_sourcedir $(CURDIR)" \
	    --define "_srcrpmdir $(CURDIR)" \
	    $(NAME).spec

rpm: $(TARBALL)
	rpmbuild -bb \
	    --define "pkg_version $(VERSION)" \
	    --define "_sourcedir $(CURDIR)" \
	    --define "_rpmdir $(CURDIR)" \
	    $(NAME).spec

clean:
	rm -f $(TARBALL) *.src.rpm
	rm -rf x86_64/
