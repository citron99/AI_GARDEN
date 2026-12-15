from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.package_release import MANIFEST_NAME, build_archive
from scripts.seed_demo_users import seed_demo_users, settings


def test_release_archive_is_clean_and_deterministic(tmp_path: Path):
    source = tmp_path / "project"
    source.mkdir()
    (source / "app.py").write_text("print('safe')\n", encoding="utf-8")
    (source / ".env.example").write_text("KEY=example\n", encoding="utf-8")
    (source / MANIFEST_NAME).write_text("stale manifest\n", encoding="utf-8")
    for relative in (
        ".env",
        ".venv/secret.txt",
        ".git/config",
        ".agents/state.json",
        "uploads/user.jpg",
        "test_uploads/test.png",
        "database.db",
        "old.zip",
        "__pycache__/app.pyc",
    ):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("private", encoding="utf-8")

    first = tmp_path / "first.zip"
    second = tmp_path / "second.zip"
    first_count, first_digest = build_archive(source, first)
    second_count, second_digest = build_archive(source, second)

    assert first_count == second_count == 2
    assert first_digest == second_digest
    with ZipFile(first) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names))
        assert names.count(MANIFEST_NAME) == 1
        assert set(names) == {".env.example", "app.py", MANIFEST_NAME}
        manifest = archive.read(MANIFEST_NAME).decode("utf-8")
        assert "app.py" in manifest
        assert ".env.example" in manifest
        assert "private" not in manifest


def test_repacking_extracted_archive_does_not_duplicate_manifest(tmp_path: Path):
    source = tmp_path / "extracted"
    source.mkdir()
    (source / "app.py").write_text("print('safe')\n", encoding="utf-8")
    (source / MANIFEST_NAME).write_text("old manifest\n", encoding="utf-8")

    output = tmp_path / "repacked.zip"
    count, _ = build_archive(source, output)

    assert count == 1
    with ZipFile(output) as archive:
        assert archive.namelist() == ["app.py", MANIFEST_NAME]


def test_release_archive_excludes_env_variants_and_symlinks(tmp_path: Path, monkeypatch):
    source = tmp_path / "project"
    source.mkdir()
    (source / "app.py").write_text("print('safe')\n", encoding="utf-8")
    (source / ".env.production").write_text("SECRET=private\n", encoding="utf-8")
    (source / "linked.txt").write_text("private\n", encoding="utf-8")
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda path: path.name == "linked.txt",
    )

    output = tmp_path / "release.zip"
    build_archive(source, output)

    with ZipFile(output) as archive:
        assert set(archive.namelist()) == {"app.py", MANIFEST_NAME}


def test_demo_seed_rejects_production_case_insensitively(monkeypatch):
    monkeypatch.setattr(settings, "environment", "PrOdUcTiOn")
    with pytest.raises(RuntimeError, match="production"):
        seed_demo_users()


def test_shared_host_bootstrap_uses_atomic_lock_and_fails_on_write_errors():
    script = Path("deploy/sweb_bootstrap.sh").read_text(encoding="utf-8")
    assert 'mkdir "$LOCK"' in script
    assert 'kill -0' in script
    assert "trap " in script
    assert 'touch "$LOCK"' not in script
    assert script.count('|| { echo "wsgi write failed"; exit 1; }') == 1
    assert script.count('|| { echo "htaccess write failed"; exit 1; }') == 1


def test_shared_host_bootstrap_installs_hash_locked_a2wsgi():
    script = Path("deploy/sweb_bootstrap.sh").read_text(encoding="utf-8")
    requirements = Path("requirements.txt").read_text(encoding="utf-8")
    lock = Path("requirements.lock").read_text(encoding="utf-8")
    assert '--require-hashes -r "$REPO/requirements.lock"' in script
    assert "a2wsgi" in requirements
    assert "a2wsgi==" in lock


def test_release_archive_must_be_outside_source(tmp_path: Path):
    source = tmp_path / "project"
    source.mkdir()

    with pytest.raises(ValueError, match="outside"):
        build_archive(source, source / "release.zip")
