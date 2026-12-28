#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
VERSION=0.4.0
ARCH=all
STAGE="$(mktemp -d)/apt-try_${VERSION}_${ARCH}"
mkdir -p "$STAGE/DEBIAN" dist
make install DESTDIR="$STAGE" PREFIX=/usr >/dev/null
gzip -9 -c man/apt-try.1 > "$STAGE/usr/share/man/man1/apt-try.1.gz"
rm -f "$STAGE/usr/share/man/man1/apt-try.1"
install -D -m 0644 debian/copyright "$STAGE/usr/share/doc/apt-try/copyright"
gzip -9 -c debian/changelog > "$STAGE/usr/share/doc/apt-try/changelog.gz"
install -D -m 0755 packaging/postinst "$STAGE/DEBIAN/postinst"
install -D -m 0755 packaging/prerm "$STAGE/DEBIAN/prerm"
install -D -m 0755 packaging/postrm "$STAGE/DEBIAN/postrm"
install -D -m 0644 packaging/apt-try.logrotate "$STAGE/etc/logrotate.d/apt-try"
cat > "$STAGE/DEBIAN/control" << CTRL
Package: apt-try
Version: $VERSION
Section: admin
Priority: optional
Architecture: $ARCH
Depends: python3 (>= 3.8), apt, dpkg
Maintainer: Shuvo Halder <shuvo.halder1331@gmail.com>
Homepage: https://github.com/shuvo-halder/apt-try
Description: Trial apt installs that auto-purge if you don't keep them
 apt-try install <pkg> installs a package for a trial period
 (default 7 days). If you never run apt-try keep, the package and
 everything it pulled in are purged automatically by a daily systemd
 timer. Packages that existed before the trial, or that you marked
 manual since, are never purged.
CTRL
find "$STAGE" -type d -exec chmod 0755 {} +
dpkg-deb --build --root-owner-group "$STAGE" "dist/apt-try_${VERSION}_${ARCH}.deb"
ls -l dist/
