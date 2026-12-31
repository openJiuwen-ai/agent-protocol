from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
import sys

import pytest


@pytest.fixture
def release(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path])
    import linux_release
    return linux_release


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
def test_dependency_set(release, arch):
    pins = release.build.dependency_pins("linux_" + arch)
    windows = release.build.dependency_pins("win_amd64")
    assert {n.split("-")[0] for n in pins} == {n.split("-")[0] for n in windows}
    for name, digest in pins.items():
        if name.endswith("-none-any.whl"):
            assert windows[name] == digest
        else:
            assert "manylinux2014_" + arch in name and len(bytes.fromhex(digest)) == 32


def test_trusted_receipt_only(release, tmp_path, monkeypatch):
    archive = tmp_path / "my release.zip"
    archive.write_bytes(b"sample")
    digest = sha256(archive.read_bytes()).hexdigest()
    adjacent = archive.with_suffix(".json")
    adjacent.write_text(json.dumps(dict(ArchiveSha256=digest, Publisher="a" * 64)))
    monkeypatch.setattr(release, "STORE", tmp_path)
    args = Namespace(plugin_zip=archive, publisher=None, archive_sha256=None, fingerprint_file=None)
    with pytest.raises(ValueError, match="No local"):
        release.fingerprints(args)
    args.fingerprint_file = adjacent
    assert release.fingerprints(args)[0] == archive.resolve()
    archive.write_bytes(b"changed")
    with pytest.raises(ValueError, match="mismatch"):
        release.fingerprints(args)


@pytest.mark.parametrize("options", [[], ["--plugin-zip", "x.zip", "--from-source"]])
def test_explicit_selection(release, monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["linux_release.py", "setup", *options])
    with pytest.raises(SystemExit) as error:
        release.main()
    assert error.value.code == 2


def test_reject_wrong_platform(release):
    with pytest.raises(ValueError, match="matching CPython"):
        release.check_platform("unsupported")
