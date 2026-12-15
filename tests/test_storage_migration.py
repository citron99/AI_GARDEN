from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import select

from app.config import settings
from app.database import SessionLocal, engine
from app.models import (
    Garden,
    Plant,
    PlantPhoto,
    StorageDeletionOutbox,
    StorageMigrationRecord,
    User,
)
from app.services.storage_migration_service import migrate_local_photos_to_s3
from app.services.storage_outbox_service import (
    enqueue_photo_deletions,
    process_storage_deletion_outbox,
)


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.put_count = 0

    def put_object(self, **kwargs):
        self.put_count += 1
        self.objects[kwargs["Key"]] = {
            "body": kwargs["Body"],
            "metadata": kwargs["Metadata"],
        }

    def head_object(self, **kwargs):
        item = self.objects[kwargs["Key"]]
        return {"ContentLength": len(item["body"]), "Metadata": item["metadata"]}


def test_local_photo_migration_is_dry_run_verified_and_idempotent(monkeypatch):
    monkeypatch.setattr(settings, "s3_bucket", "private-photo-bucket")
    content = b"verified-image-content"
    source = (settings.upload_dir / "1" / "legacy.jpg").resolve()
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(content)
    with SessionLocal() as db:
        user = User(email="storage-migration@example.com", name="Storage", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Migration garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Rose", growing_place="open_ground")
        db.add(plant)
        db.flush()
        photo = PlantPhoto(
            plant_id=plant.id,
            file_path=str(source),
            storage_key=str(source),
            content_type="image/jpeg",
        )
        db.add(photo)
        db.commit()
        photo_id = photo.id

    fake = FakeS3()
    with SessionLocal() as db:
        dry_run = migrate_local_photos_to_s3(db, client=fake)
        assert dry_run == {
            "eligible": 1, "planned": 1, "uploaded": 0, "verified": 0,
            "failed": 0, "remaining": 1, "ready_to_switch": False,
        }
        assert fake.put_count == 0

        migrated = migrate_local_photos_to_s3(db, execute=True, client=fake)
        assert migrated["uploaded"] == 1
        assert migrated["verified"] == 1
        assert migrated["remaining"] == 0
        assert migrated["ready_to_switch"] is True
        photo = db.get(PlantPhoto, photo_id)
        assert photo.storage_key.startswith(f"legacy/{photo.plant_id}/{photo.id}-")
        assert not Path(photo.storage_key).is_absolute()
        journal = db.scalar(select(StorageMigrationRecord).where(
            StorageMigrationRecord.photo_id == photo_id,
        ))
        assert journal.status == "completed"
        assert len(journal.checksum_sha256) == 64

        repeated = migrate_local_photos_to_s3(db, execute=True, client=fake)
        assert repeated["uploaded"] == 0
        assert repeated["verified"] == 1
        assert repeated["ready_to_switch"] is True
        assert fake.put_count == 1

        source.unlink()
        verified = migrate_local_photos_to_s3(db, verify_only=True, client=fake)
        assert verified["verified"] == 1
        assert verified["ready_to_switch"] is True

        monkeypatch.setattr(settings, "storage_backend", "s3")
        deleted = []
        fail_s3 = True

        def delete_reference(backend, storage_key, file_path):
            nonlocal fail_s3
            if backend == "s3" and fail_s3:
                raise RuntimeError("temporary S3 outage")
            deleted.append((backend, storage_key, file_path))

        monkeypatch.setattr(
            "app.services.storage_outbox_service.delete_storage_reference",
            delete_reference,
        )
        assert enqueue_photo_deletions(db, [photo]) == 2
        db.commit()
        queued = list(db.scalars(
            select(StorageDeletionOutbox).order_by(StorageDeletionOutbox.id)
        ))
        assert [(item.backend, item.storage_key, item.file_path) for item in queued] == [
            ("s3", photo.storage_key, None),
            ("local", None, str(source)),
        ]

        now = datetime.now(UTC)
        assert process_storage_deletion_outbox(db, now=now) == {
            "completed": 1,
            "failed": 1,
        }
        fail_s3 = False
        assert process_storage_deletion_outbox(db, now=now) == {
            "completed": 0,
            "failed": 0,
        }
        assert process_storage_deletion_outbox(
            db, now=now + timedelta(minutes=3)
        ) == {"completed": 1, "failed": 0}
        assert deleted == [
            ("local", None, str(source)),
            ("s3", photo.storage_key, None),
        ]


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Требуется PostgreSQL FOR UPDATE")
def test_postgres_photo_deletion_waits_for_migration_upload(monkeypatch):
    monkeypatch.setattr(settings, "s3_bucket", "private-photo-bucket")
    monkeypatch.setattr(settings, "storage_backend", "s3")
    content = b"concurrent-image-content"
    source = (settings.upload_dir / "1" / "concurrent.jpg").resolve()
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(content)
    with SessionLocal() as db:
        user = User(email="storage-race@example.com", name="Storage", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Race garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Rose", growing_place="open_ground")
        db.add(plant)
        db.flush()
        photo = PlantPhoto(
            plant_id=plant.id,
            file_path=str(source),
            storage_key=str(source),
            content_type="image/jpeg",
        )
        db.add(photo)
        db.commit()
        photo_id = photo.id

    class BlockingS3(FakeS3):
        def __init__(self):
            super().__init__()
            self.upload_started = Event()
            self.finish_upload = Event()

        def put_object(self, **kwargs):
            self.upload_started.set()
            assert self.finish_upload.wait(timeout=10)
            super().put_object(**kwargs)

    fake = BlockingS3()
    deletion_attempted = Event()

    def migrate():
        with SessionLocal() as db:
            return migrate_local_photos_to_s3(db, execute=True, client=fake)

    def delete():
        with SessionLocal() as db:
            photo = db.get(PlantPhoto, photo_id)
            deletion_attempted.set()
            enqueue_photo_deletions(db, [photo])
            db.delete(photo)
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        migration = pool.submit(migrate)
        assert fake.upload_started.wait(timeout=10)
        deletion = pool.submit(delete)
        assert deletion_attempted.wait(timeout=10)
        try:
            with pytest.raises(FutureTimeoutError):
                deletion.result(timeout=0.2)
        finally:
            fake.finish_upload.set()
        assert migration.result(timeout=10)["uploaded"] == 1
        deletion.result(timeout=10)

    with SessionLocal() as db:
        queued = list(db.scalars(
            select(StorageDeletionOutbox).order_by(StorageDeletionOutbox.id)
        ))
        assert [(item.backend, item.storage_key, item.file_path) for item in queued] == [
            ("s3", next(iter(fake.objects)), None),
            ("local", None, str(source)),
        ]
