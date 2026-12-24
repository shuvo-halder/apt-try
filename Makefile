PREFIX ?= /usr
DESTDIR ?=
VERSION := 0.1.0
.PHONY: all test install uninstall deb clean
all:
	@echo "apt-try $(VERSION) - run 'make test', 'make install' or 'make deb'"
test:
	python3 -m unittest discover -s tests -v
install:
	install -D -m 0755 apt-try.py $(DESTDIR)$(PREFIX)/bin/apt-try
	install -D -m 0644 man/apt-try.1 $(DESTDIR)$(PREFIX)/share/man/man1/apt-try.1
	install -D -m 0644 README.md $(DESTDIR)$(PREFIX)/share/doc/apt-try/README.md
uninstall:
	rm -f $(DESTDIR)$(PREFIX)/bin/apt-try
	rm -f $(DESTDIR)$(PREFIX)/share/man/man1/apt-try.1
	rm -rf $(DESTDIR)$(PREFIX)/share/doc/apt-try
deb:
	bash packaging/build-deb.sh
clean:
	rm -rf dist build __pycache__ tests/__pycache__
