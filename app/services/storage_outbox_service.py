from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import PlantPhoto, StorageDeletionOutbox
from app.services.storage_service import delete_storage_reference


def enqueue_photo_deletions(db: Session, photos: list[PlantPhoto]) -> int:
    queued = 0
    for photo_id in sorted({photo.id for photo in photos}):
        photo = db.scalar(
            select(PlantPhoto)
            .where(PlantPhoto.id == photo_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if photo is None:
            continue
        if photo.storage_key and settings.storage_backend == "s3":
            db.add(StorageDeletionOutbox(
                backend="s3",
                storage_key=photo.storage_key,
            ))
            queued += 1
        if photo.file_path:
            db.add(StorageDeletionOutbox(
                backend="local",
                file_path=photo.file_path,
            ))
            queued += 1
        elif photo.storage_key and settings.storage_backend != "s3":
            db.add(StorageDeletionOutbox(
                backend="local",
                storage_key=photo.storage_key,
            ))
            queued += 1
    return queued


def process_storage_deletion_outbox(
    db: Session,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> dict[str, int]:
    now = now or datetime.now(UTC)
    items = list(db.scalars(
        select(StorageDeletionOutbox)
        .where(
            StorageDeletionOutbox.status.in_(("pending", "retry")),
            or_(
                StorageDeletionOutbox.next_attempt_at.is_(None),
                StorageDeletionOutbox.next_attempt_at <= now,
            ),
        )
        .order_by(StorageDeletionOutbox.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ))
    completed = 0
    failed = 0
    for item in items:
        item.attempts += 1
        try:
            delete_storage_reference(item.backend, item.storage_key, item.file_path)
        except Exception as exc:  # noqa: BLE001 -- любая ошибка удаления ставит элемент на повторную попытку
            item.status = "retry"
            item.last_error = str(exc)[:300]
            item.next_attempt_at = now + timedelta(minutes=min(60, 2 ** min(item.attempts, 6)))
            failed += 1
        else:
            item.status = "completed"
            item.last_error = None
            item.next_attempt_at = None
            item.completed_at = now
            completed += 1
    db.commit()
    return {"completed": completed, "failed": failed}
