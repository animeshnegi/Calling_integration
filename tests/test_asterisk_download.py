"""Offline regression checks for upstream HTTP errors and BuildKit cache safety."""
import hashlib
import os
from pathlib import Path
import subprocess

SCRIPT = Path(__file__).resolve().parents[1] / 'asterisk/download-source.sh'


def run_download(tmp_path, *, legacy=False, corrupt=False, fail=False, github_only=False):
    binary = tmp_path / 'bin'
    binary.mkdir()
    curl = binary / 'curl'
    digest = hashlib.sha256(b'archive').hexdigest()
    curl.write_text('''#!/bin/sh
for arg; do
 case "$arg" in https:*) url=$arg;; esac
 previous=${current:-}; current=$arg
 if [ "$previous" = '--output' ]; then output=$arg; fi
done
printf '%s\\n' "$url" >> urls
if [ "$FAIL" = 1 ]; then echo 'HTTP 404' >&2; exit 22; fi
if [ "$GITHUB_ONLY" = 1 ]; then
 case "$url" in https://github.com/asterisk/asterisk/releases/download/*) ;; *) exit 22;; esac
fi
case "$url" in
 *.tar.gz) printf archive > "$output";;
 *.tar.gz.sha256)
   if [ "$LEGACY" = 1 ]; then exit 22; fi
   printf '%s  asterisk-22.11.0.tar.gz\\n' "$DIGEST" > "$output";;
 *.sha256) printf '%s  asterisk-22.11.0.tar.gz\\n' "$DIGEST" > "$output";;
esac
''')
    curl.chmod(0o755)
    if corrupt:
        (tmp_path / 'asterisk-22.11.0.tar.gz').write_bytes(b'partial')
    env = dict(os.environ, PATH=f'{binary}:{os.environ["PATH"]}',
               DIGEST=digest, LEGACY=str(int(legacy)), FAIL=str(int(fail)), GITHUB_ONLY=str(int(github_only)))
    return subprocess.run(['sh', str(SCRIPT), '22.11.0'], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=10)


def test_archive_checksum_filename(tmp_path):
    assert run_download(tmp_path).returncode == 0
    assert '.tar.gz.sha256' in (tmp_path / 'urls').read_text()


def test_legacy_checksum_fallback(tmp_path):
    assert run_download(tmp_path, legacy=True).returncode == 0
    assert 'asterisk-22.11.0.sha256' in (tmp_path / 'urls').read_text()


def test_corrupt_cached_archive_is_removed(tmp_path):
    assert run_download(tmp_path, corrupt=True).returncode != 0
    assert not (tmp_path / 'asterisk-22.11.0.tar.gz').exists()
    assert not (tmp_path / 'asterisk-22.11.0.tar.gz.sha256').exists()


def test_http_failure_reports_source_and_does_not_cache(tmp_path):
    result = run_download(tmp_path, fail=True)
    assert result.returncode != 0
    assert 'Source download failed:' in result.stderr
    assert not list(tmp_path.glob('*.part'))


def test_official_github_release_fallback_when_download_server_returns_404(tmp_path):
    result = run_download(tmp_path, github_only=True)
    assert result.returncode == 0, result.stderr
    urls = (tmp_path / 'urls').read_text()
    assert 'https://github.com/asterisk/asterisk/releases/download/22.11.0/asterisk-22.11.0.tar.gz' in urls
    assert 'https://github.com/asterisk/asterisk/releases/download/22.11.0/asterisk-22.11.0.sha256' in urls
    assert 'OK' in result.stdout
