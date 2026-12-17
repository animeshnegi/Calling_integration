#!/bin/sh
# Download verified upstream release files without caching partial responses.
set -eu
version=${1:?Asterisk version is required}
case "$version" in *[!0-9.]*|'') echo 'Invalid Asterisk version' >&2; exit 1;; esac
archive="asterisk-${version}.tar.gz"
base=https://downloads.asterisk.org/pub/telephony/asterisk
release="https://github.com/asterisk/asterisk/releases/download/$version"
fetch() {
    echo "Downloading $1" >&2
    curl --fail --show-error --location --retry 4 --retry-delay 3 \
        --connect-timeout 30 --max-time 600 "$1" --output "$2.part" && mv "$2.part" "$2"
}
trap 'rm -f "$archive.part" "$archive.sha256.part"' EXIT HUP INT TERM
if [ ! -s "$archive" ]; then
    fetch "$base/$archive" "$archive" || \
    fetch "$base/old-releases/$archive" "$archive" || \
    fetch "$release/$archive" "$archive" || {
        echo "Source download failed: all official release locations failed for $archive. Check the HTTP errors above." >&2
        exit 1
    }
fi
# Upstream checksum naming varies between release layouts. Never skip verification.
if [ ! -s "$archive.sha256" ]; then
    fetch "$base/$archive.sha256" "$archive.sha256" || \
    fetch "$base/asterisk-${version}.sha256" "$archive.sha256" || \
    fetch "$base/old-releases/asterisk-${version}.sha256" "$archive.sha256" || \
    fetch "$release/asterisk-${version}.sha256" "$archive.sha256" || {
        echo 'All official checksum URLs failed; refusing unverified source.' >&2
        exit 1
    }
fi
if ! sha256sum --check "$archive.sha256"; then
    echo 'Checksum verification failed; removing cached archive/checksum. Retry the build.' >&2
    rm -f "$archive" "$archive.sha256"
    exit 1
fi
