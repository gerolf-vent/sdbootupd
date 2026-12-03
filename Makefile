NAME     = sdbootupd
VERSION  = 0.0.0
BUILDDIR = build

TARBALL = $(BUILDDIR)/$(NAME)-$(VERSION).tar.gz
SOURCES = sdbootupctl.py sdbootupd-update.service sdbootupd-cleanup.service sdbootupd-tpm2-autoenroll.service sdbootupd.preset LICENSE

.PHONY: tarball srpm rpm clean

tarball: $(TARBALL)

$(TARBALL): $(SOURCES)
	mkdir -p $(BUILDDIR)
	tar czf $@ --transform 's|^|$(NAME)-$(VERSION)/|' $^

srpm: $(TARBALL)
	rpmbuild -bs \
	    --define "pkg_version $(VERSION)" \
	    --define "_sourcedir $(CURDIR)/$(BUILDDIR)" \
	    --define "_srcrpmdir $(CURDIR)/$(BUILDDIR)" \
	    $(NAME).spec

rpm: $(TARBALL)
	rpmbuild -bb \
	    --define "pkg_version $(VERSION)" \
	    --define "_sourcedir $(CURDIR)/$(BUILDDIR)" \
	    --define "_rpmdir $(CURDIR)/$(BUILDDIR)" \
	    $(NAME).spec

clean:
	rm -rf $(BUILDDIR)
