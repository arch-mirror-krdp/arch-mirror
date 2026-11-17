# sudo make install     install, create the arch-mirror user and /srv/arch-mirror
# sudo make uninstall   remove what install put in place; keeps config, data and the user
# Any systemd Linux with GNU coreutils/tar, rsync, flock and docker. DESTDIR is for staging.
PREFIX  ?= /usr/local
DESTDIR ?=
BIN      = $(DESTDIR)$(PREFIX)/bin
DOC      = $(DESTDIR)$(PREFIX)/share/doc/arch-mirror
ETC      = $(DESTDIR)/etc
UNITS    = $(ETC)/systemd/system
LIVE     = [ -z "$(DESTDIR)" ] && [ -d /run/systemd/system ]

install:
	@missing=; for c in bash rsync tar flock sha256sum docker systemd-sysusers systemd-tmpfiles; do \
	  command -v $$c >/dev/null || missing="$$missing $$c"; done; \
	tar --version 2>/dev/null | grep -q 'GNU tar' || missing="$$missing GNU-tar"; \
	[ -z "$$missing" ] || [ -n "$(DESTDIR)" ] || { echo "missing:$$missing (Ubuntu: apt install rsync docker.io)" >&2; exit 1; }
	install -Dm755 arch-mirror $(BIN)/arch-mirror
	install -Dm644 README.md $(DOC)/README.md
	install -Dm644 LICENSE $(DOC)/LICENSE
	@# config is the admin's once installed: never overwritten
	[ -e $(ETC)/arch-mirror/arch-mirror.conf ] || install -Dm644 arch-mirror.conf $(ETC)/arch-mirror/arch-mirror.conf
	[ -e $(ETC)/arch-mirror/aur-packages ] || install -Dm644 aur-packages $(ETC)/arch-mirror/aur-packages
	install -d $(ETC)/arch-mirror/pkgbuilds
	install -d $(UNITS)
	sed 's|/usr/bin/|$(PREFIX)/bin/|; s|/usr/share/doc/|$(PREFIX)/share/doc/|' systemd/arch-mirror.service > $(UNITS)/arch-mirror.service
	install -m644 systemd/arch-mirror.timer $(UNITS)/arch-mirror.timer
	install -Dm644 systemd/arch-mirror.sysusers $(ETC)/sysusers.d/arch-mirror.conf
	install -Dm644 systemd/arch-mirror.tmpfiles $(ETC)/tmpfiles.d/arch-mirror.conf
	@if [ -z "$(DESTDIR)" ]; then systemd-sysusers arch-mirror.conf && systemd-tmpfiles --create arch-mirror.conf; fi
	@if $(LIVE); then systemctl daemon-reload; fi
	@echo "installed. start the daily timer: sudo systemctl enable --now arch-mirror.timer"

uninstall:
	-@if $(LIVE); then systemctl disable --now arch-mirror.timer arch-mirror.service 2>/dev/null; fi
	rm -f $(BIN)/arch-mirror $(UNITS)/arch-mirror.service $(UNITS)/arch-mirror.timer \
	  $(ETC)/sysusers.d/arch-mirror.conf $(ETC)/tmpfiles.d/arch-mirror.conf
	rm -rf $(DOC)
	-@if $(LIVE); then systemctl daemon-reload; fi
	@echo "removed. kept: /etc/arch-mirror, the mirror data (ROOT in the config, default /srv/arch-mirror)"
	@echo "and the arch-mirror user; remove them by hand if you want them gone (userdel arch-mirror)."

.PHONY: install uninstall
