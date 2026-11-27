#!/bin/bash
# Fetch the `bwrap` binary of Ubuntu's bubblewrap package without root, and verify it.
#
# `apt-get download` does not work for users on RIKYU, so the chain apt would check is checked by
# hand: the archive key signs InRelease, InRelease lists the SHA-256 of Packages.xz, and Packages.xz
# lists the SHA-256 of the .deb. The binary only needs libcap and libselinux, which the nodes have.
#
# Usage: fetch_bwrap.sh <workdir> <destination>
set -euo pipefail
work=$1 dest=$2
base=https://ports.ubuntu.com/ubuntu-ports
keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg
codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
case $(uname -m) in aarch64) deb_arch=arm64 ;; x86_64) deb_arch=amd64; base=https://archive.ubuntu.com/ubuntu ;; *) echo "unsupported arch" >&2; exit 1 ;; esac

mkdir -p "$work" && cd "$work"
for suite in "$codename-security" "$codename-updates" "$codename"; do
  curl -sSfL -m 120 "$base/dists/$suite/InRelease" -o InRelease
  gpgv --quiet --keyring "$keyring" --output Release.$suite InRelease
  index=main/binary-$deb_arch/Packages.xz
  curl -sSfL -m 300 "$base/dists/$suite/$index" -o Packages.xz
  want=$(awk -v f="$index" '/^SHA256:/{s=1;next} /^[^ ]/{s=0} s && $3==f{print $1}' Release.$suite)
  echo "$want  Packages.xz" | sha256sum -c --quiet -
  xz -dc Packages.xz | awk -v RS= '/(^|\n)Package: bubblewrap\n/' > stanza
  [ -s stanza ] && break
done
[ -s stanza ] || { echo "bubblewrap not found in the $codename archive" >&2; exit 1; }
file=$(awk '$1=="Filename:"{print $2}' stanza)
sha=$(awk '$1=="SHA256:"{print $2}' stanza)
echo "bubblewrap $(awk '$1=="Version:"{print $2}' stanza) from $suite: $file"
curl -sSfL -m 300 "$base/$file" -o bwrap.deb
echo "$sha  bwrap.deb" | sha256sum -c -
dpkg-deb -x bwrap.deb x
mkdir -p "$(dirname "$dest")"
install -m 755 x/usr/bin/bwrap "$dest.tmp.$$"
mv "$dest.tmp.$$" "$dest"
echo "installed $dest"
