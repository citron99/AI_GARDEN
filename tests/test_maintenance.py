from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import (
    AccountActionToken,
    AIRequestLog,
    AuthSession,
    BillingEvent,
    DiagnosisJob,
    Garden,
    Partner,
    Plant,
    PlantPhoto,
    Product,
    ProductRecommendationRule,
    RegulatedProductRegistration,
    StorageDeletionOutbox,
    TelegramLinkToken,
    TelegramUpdate,
    User,
    UserNotification,
)
from app.services.maintenance_service import cleanup_expired_records, recover_stale_diagnosis_jobs
from app.services.product_registry_service import revalidate_registry_rules


def test_cleanup_removes_only_expired_operational_records():
    now = datetime(2026, 7, 14, 12, tzinfo=UTC)
    old = now - timedelta(days=400)
    future = now + timedelta(days=30)

    with SessionLocal() as db:
        user = User(email="retention@example.com", name="Retention", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Retention garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Retention plant")
        db.add(plant)
        db.flush()
        db.add_all([
            PlantPhoto(
                plant_id=plant.id, storage_key="retention/old.jpg",
                content_type="image/jpeg", size_bytes=100, created_at=old,
            ),
            PlantPhoto(
                plant_id=plant.id, storage_key="retention/fresh.jpg",
                content_type="image/jpeg", size_bytes=100, created_at=now,
            ),
        ])

        for suffix, created_at, completed_at in (("old", old, old), ("fresh", now, now)):
            db.add(DiagnosisJob(
                id=f"00000000-0000-0000-0000-{1 if suffix == 'old' else 2:012d}",
                user_id=user.id,
                plant_id=plant.id,
                status="succeeded",
                operation="create",
                payload={},
                created_at=created_at,
                completed_at=completed_at,
            ))
            db.add(AIRequestLog(
                user_id=user.id,
                request_id=f"request-{suffix}",
                provider="mock",
                model_name="mock",
                prompt_version="test",
                success=True,
                created_at=created_at,
            ))
            db.add(UserNotification(
                user_id=user.id,
                kind="reminder",
                title=suffix,
                body=suffix,
                event_at=created_at,
                deduplication_key=f"notification-{suffix}",
                created_at=created_at,
            ))
            db.add(TelegramUpdate(update_id=1 if suffix == "old" else 2, created_at=created_at))
            db.add(BillingEvent(
                provider_event_id=f"billing-{suffix}",
                event_type="test",
                created_at=created_at,
            ))

        db.add_all([
            TelegramLinkToken(user_id=user.id, token_hash="telegram-old", expires_at=old, created_at=old),
            TelegramLinkToken(user_id=user.id, token_hash="telegram-fresh", expires_at=future, created_at=now),
            AuthSession(
                id="10000000-0000-0000-0000-000000000001",
                user_id=user.id,
                refresh_token_hash="session-old",
                expires_at=old,
                created_at=old,
            ),
            AuthSession(
                id="10000000-0000-0000-0000-000000000002",
                user_id=user.id,
                refresh_token_hash="session-fresh",
                expires_at=future,
                created_at=now,
            ),
            AccountActionToken(
                id="20000000-0000-0000-0000-000000000001",
                user_id=user.id,
                purpose="verify_email",
                token_hash="account-old",
                expires_at=old,
                created_at=old,
            ),
            AccountActionToken(
                id="20000000-0000-0000-0000-000000000002",
                user_id=user.id,
                purpose="verify_email",
                token_hash="account-fresh",
                expires_at=future,
                created_at=now,
            ),
        ])
        db.commit()

        counts = cleanup_expired_records(db, now=now)

        assert counts | {
            "jobs": 1,
            "notifications": 1,
            "ai_logs": 1,
            "telegram_updates": 1,
            "telegram_tokens": 1,
            "billing_events": 1,
            "auth_sessions": 1,
            "account_tokens": 1,
            "unattached_photos": 1,
        } == counts
        for model in (
            DiagnosisJob,
            AIRequestLog,
            UserNotification,
            TelegramUpdate,
            BillingEvent,
            TelegramLinkToken,
            AuthSession,
            AccountActionToken,
        ):
            assert db.scalar(select(func.count()).select_from(model)) == 1
        assert db.scalar(select(func.count()).select_from(PlantPhoto)) == 1
        assert db.scalar(select(func.count()).select_from(StorageDeletionOutbox)) == 1


def test_future_registration_invalidates_existing_recommendation_rule():
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)
    with SessionLocal() as db:
        partner = Partner(name="Future registry partner", website_url="https://future.example.com")
        db.add(partner)
        db.flush()
        product = Product(
            partner_id=partner.id,
            name="Future protection product",
            category="protection",
            product_url="https://future.example.com/product",
        )
        db.add(product)
        db.flush()
        registration = RegulatedProductRegistration(
            source_name="manual_verified",
            jurisdiction="LV",
            registration_number="FUTURE-001",
            product_name=product.name,
            status="active",
            valid_from=date(2099, 1, 1),
            source_url="https://future.example.com/registry",
            source_version="future",
            record_checksum="future-checksum",
            last_synced_at=now,
        )
        db.add(registration)
        db.flush()
        rule = ProductRecommendationRule(
            product_id=product.id,
            registry_entry_id=registration.id,
            crop_name="*",
            problem_name="*",
            safe_action="Use only according to the approved label",
            region_code="LV",
            expert_verified=True,
        )
        db.add(rule)
        db.commit()

        assert revalidate_registry_rules(db, today=date(2026, 7, 15)) == 1
        assert rule.active is False
        assert rule.expert_verified is False


def test_recovery_reserves_expired_and_orphaned_jobs_and_fails_exhausted_attempts():
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)
    old = now - timedelta(hours=1)
    future = now + timedelta(hours=1)
    with SessionLocal() as db:
        user = User(email="recovery@example.com", name="Recovery", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Recovery garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Recovery plant")
        db.add(plant)
        db.flush()
        jobs = [
            DiagnosisJob(
                id="30000000-0000-0000-0000-000000000001", user_id=user.id, plant_id=plant.id,
                status="running", operation="create", payload={}, attempts=1,
                execution_token="expired-token", lease_expires_at=old, created_at=old,
            ),
            DiagnosisJob(
                id="30000000-0000-0000-0000-000000000002", user_id=user.id, plant_id=plant.id,
                status="running", operation="create", payload={}, attempts=3,
                execution_token="exhausted-token", lease_expires_at=old, created_at=old,
            ),
            DiagnosisJob(
                id="30000000-0000-0000-0000-000000000003", user_id=user.id, plant_id=plant.id,
                status="running", operation="create", payload={}, attempts=1,
                execution_token="fresh-token", lease_expires_at=future, created_at=old,
            ),
            DiagnosisJob(
                id="30000000-0000-0000-0000-000000000004", user_id=user.id, plant_id=plant.id,
                status="queued", operation="create", payload={}, attempts=0, created_at=old,
            ),
            DiagnosisJob(
                id="30000000-0000-0000-0000-000000000005", user_id=user.id, plant_id=plant.id,
                status="queued", operation="create", payload={}, attempts=0, created_at=old,
                celery_task_id="lost-celery-message",
            ),
        ]
        db.add_all(jobs)
        db.commit()

        result = recover_stale_diagnosis_jobs(db, now=now)
        assert set(result["task_ids"]) == {jobs[0].id, jobs[3].id, jobs[4].id}
        assert result["failed"] == [jobs[1].id]
        db.expire_all()
        assert db.get(DiagnosisJob, jobs[0].id).status == "queued"
        assert db.get(DiagnosisJob, jobs[0].id).execution_token is None
        assert db.get(DiagnosisJob, jobs[0].id).celery_task_id == result["task_ids"][jobs[0].id]
        assert db.get(DiagnosisJob, jobs[1].id).status == "failed"
        assert db.get(DiagnosisJob, jobs[1].id).error_type == "lease_expired"
        assert db.get(DiagnosisJob, jobs[2].id).status == "running"
        assert db.get(DiagnosisJob, jobs[3].id).celery_task_id == result["task_ids"][jobs[3].id]


def test_cleanup_preserves_photos_referenced_by_active_jobs():
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)
    old = now - timedelta(days=2)
    with SessionLocal() as db:
        user = User(email="active-photo@example.com", name="Active", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Active garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Active plant")
        db.add(plant)
        db.flush()
        active_photo = PlantPhoto(
            plant_id=plant.id, storage_key="active-job/photo.jpg",
            content_type="image/jpeg", size_bytes=100, created_at=old,
        )
        unused_photo = PlantPhoto(
            plant_id=plant.id, storage_key="active-job/unused.jpg",
            content_type="image/jpeg", size_bytes=100, created_at=old,
        )
        db.add_all([active_photo, unused_photo])
        db.flush()
        db.add(DiagnosisJob(
            id="30000000-0000-0000-0000-000000000050",
            user_id=user.id,
            plant_id=plant.id,
            status="queued",
            operation="create",
            payload={"photo_ids": [active_photo.id]},
            celery_task_id="queued-task",
        ))
        db.commit()
        active_photo_id = active_photo.id
        unused_photo_id = unused_photo.id

        counts = cleanup_expired_records(db, now=now)

        assert counts["unattached_photos"] == 1
        assert db.get(PlantPhoto, active_photo_id) is not None
        assert db.get(PlantPhoto, unused_photo_id) is None


def test_failed_lease_claim_returns_the_job_to_recovery(monkeypatch):
    """Воркер, упавший на захвате leased, оставлял за собой celery_task_id, а
    прогон восстановления берёт только queued без него — задача зависала
    навсегда. Теперь ссылка сбрасывается, и задача идёт через retry."""
    from sqlalchemy.exc import OperationalError

    import app.services.diagnosis_job_service as job_service

    job_id = "30000000-0000-0000-0000-000000000099"
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)
    with SessionLocal() as db:
        user = User(email="claim-fail@example.com", name="Claim", password_hash="unused")
        db.add(user)
        db.flush()
        garden = Garden(user_id=user.id, name="Claim garden")
        db.add(garden)
        db.flush()
        plant = Plant(garden_id=garden.id, name="Claim plant")
        db.add(plant)
        db.flush()
        db.add(DiagnosisJob(
            id=job_id,
            user_id=user.id,
            plant_id=plant.id,
            status="queued",
            operation="create",
            payload={},
            attempts=0,
            created_at=now,
            celery_task_id="task-before-crash",
        ))
        db.commit()

    def refuse_claim(session, pending_job_id):
        raise OperationalError("UPDATE diagnosis_jobs", {}, RuntimeError("database is locked"))

    monkeypatch.setattr(job_service, "_claim_job", refuse_claim)
    with pytest.raises(job_service.RetryableDiagnosisJob):
        job_service.process_diagnosis_job(job_id)

    with SessionLocal() as db:
        job = db.get(DiagnosisJob, job_id)
        assert job.status == "queued"
        assert job.celery_task_id is None
