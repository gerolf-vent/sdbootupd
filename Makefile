NAME    = sdbootupd
VERSION = 0.0.0

TARBALL = $(NAME)-$(VERSION).tar.gz
SOURCES = sdbootctl.py ostree-finalize-staged.service LICENSE

.PHONY: tarball srpm rpm clean

tarball: $(TARBALL)

$(TARBALL): $(SOURCES)
	tar czf $@ --transform 's|^|$(NAME)-$(VERSION)/|' $^

srpm: $(TARBALL)
	rpmbuild -bs \
	    --define "_sourcedir $(CURDIR)" \
	    --define "_srcrpmdir $(CURDIR)" \
	    $(NAME).spec

rpm: $(TARBALL)
	rpmbuild -bb \
	    --define "_sourcedir $(CURDIR)" \
	    --define "_rpmdir $(CURDIR)" \
	    $(NAME).spec

clean:
	rm -f $(TARBALL) *.src.rpm
	rm -rf noarch/
