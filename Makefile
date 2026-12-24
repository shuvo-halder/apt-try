PREFIX ?= /usr
DESTDIR ?=
VERSION := 0.3.0
.PHONY: all test install uninstall deb clean
all:
	@echo "apt-try $(VERSION) - run 'make test', 'make install' or 'make deb'"
test:
	python3 -m unittest discover -s tests -v
install:
	install -D -m 0755 apt-try.py $(DESTDIR)$(PREFIX)/bin/apt-try
	install -D -m 0644 man/apt-try.1 $(DESTDIR)$(PREFIX)/share/man/man1/apt-try.1
	install -D -m 0644 README.md $(DESTDIR)$(PREFIX)/share/doc/apt-try/README.md
	install -D -m 0644 packaging/apt-try.conf.example $(DESTDIR)$(PREFIX)/share/doc/apt-try/apt-try.conf.example
	install -D -m 0644 completions/apt-try.bash $(DESTDIR)$(PREFIX)/share/bash-completion/completions/apt-try
	install -D -m 0644 completions/_apt-try $(DESTDIR)$(PREFIX)/share/zsh/vendor-completions/_apt-try
uninstall:
	rm -f $(DESTDIR)$(PREFIX)/bin/apt-try
	rm -f $(DESTDIR)$(PREFIX)/share/man/man1/apt-try.1
	rm -rf $(DESTDIR)$(PREFIX)/share/doc/apt-try
	rm -f $(DESTDIR)$(PREFIX)/share/bash-completion/completions/apt-try
	rm -f $(DESTDIR)$(PREFIX)/share/zsh/vendor-completions/_apt-try
deb:
	bash packaging/build-deb.sh
clean:
	rm -rf dist build __pycache__ tests/__pycache__
