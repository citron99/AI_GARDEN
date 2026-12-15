from datetime import UTC, datetime, timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.database import SessionLocal
from app.models import Reminder, TelegramAccount, User, UserNotification
from app.services import notification_service


def test_blocked_user_gets_no_generated_notifications(client):
    response = client.post("/api/v1/auth/register", json={
        "email": "blocked@example.com",
        "name": "Blocked",
        "password": "strong-password",
        "language": "en",
    })
    assert response.status_code == 201
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    garden = client.post(
        "/api/v1/gardens",
        headers=headers,
        json={"name": "Garden", "kind": "greenhouse", "location": "Riga"},
    )
    assert garden.status_code == 201
    plant = client.post("/api/v1/plants", headers=headers, json={
        "garden_id": garden.json()["id"],
        "name": "Apple",
        "taxon_id": "solanum.lycopersicum",
        "growing_place": "greenhouse",
        "region": "Riga",
    })
    assert plant.status_code == 201

    # 20.09 попадает и напоминание, и сезонная задача (осенняя уборка),
    # поэтому без фильтра по is_blocked тест упал бы на любом из путей.
    now = datetime(2026, 9, 19, 12, tzinfo=UTC)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "blocked@example.com"))
        user.is_blocked = True
        db.add(Reminder(
            plant_id=plant.json()["id"],
            kind="watering",
            title="Water the apple tree",
            due_at=now + timedelta(hours=2),
        ))
        db.commit()

    with SessionLocal() as db:
        assert notification_service.generate_due_notifications(
            db, now=now, include_weather=False
        ) == 0
        assert db.scalars(select(UserNotification)).all() == []


def test_pending_notification_is_delivered_to_telegram_once(client, monkeypatch):
    response = client.post("/api/v1/auth/register", json={
        "email": "proactive@example.com",
        "name": "Proactive",
        "password": "strong-password",
        "language": "en",
    })
    assert response.status_code == 201
    now = datetime(2026, 7, 13, 8, tzinfo=UTC)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "proactive@example.com"))
        db.add(TelegramAccount(user_id=user.id, chat_id=123456, language="en", active=True))
        db.add(UserNotification(
            user_id=user.id,
            kind="seasonal_task",
            title="Seasonal task",
            body="Prepare frost protection",
            event_at=now + timedelta(hours=2),
            deduplication_key="test:seasonal:2026",
        ))
        db.commit()

    sent_messages = []
    monkeypatch.setattr(notification_service, "send_message", lambda chat_id, text: sent_messages.append((chat_id, text)))
    with SessionLocal() as db:
        assert notification_service.deliver_pending_telegram_notifications(db, now=now) == (1, 0)
        assert notification_service.deliver_pending_telegram_notifications(db, now=now) == (0, 0)
        item = db.scalar(select(UserNotification))
        assert item.telegram_sent_at is not None
        assert item.delivery_attempts == 1
    assert sent_messages == [(123456, "Seasonal task\nPrepare frost protection")]


def test_blocked_user_gets_no_pending_telegram_delivery(client, monkeypatch):
    response = client.post("/api/v1/auth/register", json={
        "email": "blocked-delivery@example.com",
        "name": "Blocked",
        "password": "strong-password",
    })
    assert response.status_code == 201
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "blocked-delivery@example.com"))
        user.is_blocked = True
        db.add(TelegramAccount(user_id=user.id, chat_id=123456, active=True))
        db.add(UserNotification(
            user_id=user.id,
            kind="seasonal_task",
            title="Private notification",
            body="Must not be delivered",
            event_at=datetime.now(UTC),
            deduplication_key="blocked:delivery",
        ))
        db.commit()

    sent = []
    monkeypatch.setattr(notification_service, "send_message", lambda chat_id, text: sent.append(text))
    with SessionLocal() as db:
        assert notification_service.deliver_pending_telegram_notifications(db) == (0, 0)
    assert sent == []


def test_already_sent_notifications_survive_killed_task(client, monkeypatch):
    """Задача отдачи работает с task_acks_late и жёстким time_limit: после SIGKILL
    она возвращается в очередь, поэтому уже отправленные сообщения должны быть
    записаны. Общий commit на батч терял их вместе с прогрессом задачи."""
    response = client.post("/api/v1/auth/register", json={
        "email": "interrupted@example.com",
        "name": "Interrupted",
        "password": "strong-password",
        "language": "en",
    })
    assert response.status_code == 201
    now = datetime(2026, 7, 13, 8, tzinfo=UTC)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "interrupted@example.com"))
        db.add(TelegramAccount(user_id=user.id, chat_id=246810, language="en", active=True))
        for index in range(3):
            db.add(UserNotification(
                user_id=user.id,
                kind="seasonal_task",
                title=f"Task {index}",
                body="Prepare frost protection",
                event_at=now + timedelta(minutes=index),
                deduplication_key=f"test:interrupted:{index}",
            ))
        db.commit()

    calls = []

    def send_until_killed(chat_id: int, text: str) -> None:
        calls.append(text)
        if len(calls) == 3:
            raise SoftTimeLimitExceeded

    monkeypatch.setattr(notification_service, "send_message", send_until_killed)
    with SessionLocal() as db, pytest.raises(SoftTimeLimitExceeded):
        notification_service.deliver_pending_telegram_notifications(db, now=now)

    with SessionLocal() as db:
        delivered = db.scalars(
            select(UserNotification).where(UserNotification.telegram_sent_at.is_not(None))
        ).all()
        assert len(delivered) == 2
        assert all(item.delivery_attempts == 1 for item in delivered)


def test_generation_ignores_conflict_from_stale_dedup_snapshot(client):
    response = client.post("/api/v1/auth/register", json={
        "email": "notification-race@example.com",
        "name": "Race",
        "password": "strong-password",
    })
    assert response.status_code == 201
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "notification-race@example.com"))
        user_id = user.id

    values = {
        "user_id": user_id,
        "kind": "reminder",
        "title": "Task",
        "body": "Body",
        "event_at": datetime.now(UTC),
        "key": "notification:shared-race",
    }
    with SessionLocal() as first:
        assert notification_service._add(first, set(), **values)
        first.commit()
    with SessionLocal() as second:
        assert not notification_service._add(second, set(), **values)
        second.commit()
    with SessionLocal() as db:
        assert len(list(db.scalars(select(UserNotification)))) == 1


def test_delivery_relocks_each_row_for_its_own_commit(client, monkeypatch):
    response = client.post("/api/v1/auth/register", json={
        "email": "notification-lock@example.com",
        "name": "Lock",
        "password": "strong-password",
    })
    assert response.status_code == 201
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == "notification-lock@example.com"))
        db.add(TelegramAccount(user_id=user.id, chat_id=123456, active=True))
        notification = UserNotification(
            user_id=user.id,
            kind="reminder",
            title="Task",
            body="Body",
            event_at=datetime.now(UTC),
            deduplication_key="notification:row-lock",
        )
        db.add(notification)
        db.commit()
        notification_id = notification.id

    monkeypatch.setattr(notification_service, "send_message", lambda chat_id, text: None)
    original_query = notification_service._pending_notifications_query
    queried_ids = []

    def tracking_query(now, notification_id=None):
        queried_ids.append(notification_id)
        if notification_id is None:
            return original_query(now)
        return original_query(now, notification_id=notification_id)

    monkeypatch.setattr(notification_service, "_pending_notifications_query", tracking_query)
    with SessionLocal() as db:
        assert notification_service.deliver_pending_telegram_notifications(db) == (1, 0)
    assert queried_ids == [None, notification_id]


def test_pending_delivery_query_locks_rows_on_postgres():
    now = datetime(2026, 7, 13, 8, tzinfo=UTC)
    batch = str(notification_service._pending_notifications_query(now).compile(dialect=postgresql.dialect()))
    locked = str(notification_service._pending_notifications_query(
        now, notification_id=1
    ).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" not in batch
    assert "FOR UPDATE SKIP LOCKED" in locked


def _jpeg_bytes():
    from io import BytesIO

    from PIL import Image

    output = BytesIO()
    Image.new("RGB", (32, 32), color=(46, 139, 87)).save(output, format="JPEG")
    return output.getvalue()


def _run_diagnosis(client, headers, plant_id):
    photo_id = client.post(
        f"/api/v1/plants/{plant_id}/photos",
        headers=headers,
        files=[("files", ("leaf.jpg", _jpeg_bytes(), "image/jpeg"))],
    ).json()[0]["id"]
    job = client.post(
        "/api/v1/diagnoses/async",
        headers=headers,
        json={
            "plant_id": plant_id,
            "symptoms": "Lower leaves are turning yellow",
            "damaged_part": "leaf",
            "photo_ids": [photo_id],
        },
    ).json()
    assert job["status"] == "succeeded"
    return job["diagnosis_id"]


def _register_with_telegram(client, email):
    response = client.post("/api/v1/auth/register", json={
        "email": email,
        "name": "Gardener",
        "password": "strong-password",
        "language": "en",
    })
    assert response.status_code == 201
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        db.add(TelegramAccount(user_id=user.id, chat_id=424242, language="en", active=True))
        db.commit()
    garden = client.post("/api/v1/gardens", headers=headers,
                         json={"name": "Greenhouse", "kind": "greenhouse", "location": "Riga"})
    plant = client.post("/api/v1/plants", headers=headers, json={
        "garden_id": garden.json()["id"],
        "name": "Tomato",
        "taxon_id": "solanum.lycopersicum",
        "growing_place": "greenhouse",
        "region": "Riga",
    })
    assert plant.status_code == 201
    return headers, plant.json()["id"]


def test_diagnosis_ready_notification_once_and_with_degraded_warning(client, monkeypatch):
    from app.config import settings

    headers, plant_id = _register_with_telegram(client, "diag-ready@example.com")

    # Обычный результат: уведомление без деградационного предупреждения
    first_id = _run_diagnosis(client, headers, plant_id)
    with SessionLocal() as db:
        note = db.scalar(select(UserNotification).where(UserNotification.kind == "diagnosis_ready"))
        assert note is not None
        assert note.deduplication_key == f"diagnosis_ready:{first_id}"
        assert note.title == "Diagnosis ready"
        assert "Tomato" in note.body
        assert "temporarily unavailable" not in note.body

    # Ответ резервного текстового провайдера: предупреждение добавляется
    monkeypatch.setattr(settings, "deepseek_model", "mock-rule-based")
    second_id = _run_diagnosis(client, headers, plant_id)
    assert second_id != first_id
    with SessionLocal() as db:
        notes = db.scalars(select(UserNotification).where(
            UserNotification.kind == "diagnosis_ready",
            UserNotification.deduplication_key == f"diagnosis_ready:{second_id}",
        )).all()
        assert len(notes) == 1
        assert "temporarily unavailable" in notes[0].body
        assert "backup text-only provider" in notes[0].body

    # Текст уходит в Telegram как есть
    sent_messages = []
    monkeypatch.setattr(notification_service, "send_message",
                        lambda chat_id, text: sent_messages.append((chat_id, text)))
    now = datetime.now(UTC)
    with SessionLocal() as db:
        assert notification_service.deliver_pending_telegram_notifications(db, now=now) == (2, 0)
    assert len(sent_messages) == 2
    assert all(chat_id == 424242 for chat_id, _ in sent_messages)
    assert any("temporarily unavailable" in text for _, text in sent_messages)


def test_diagnosis_failed_notification_after_exhausted_retries(client, monkeypatch):
    import app.gateway as gateway_module
    from app.ai.base import AIProviderError

    headers, plant_id = _register_with_telegram(client, "diag-failed@example.com")
    photo_id = client.post(
        f"/api/v1/plants/{plant_id}/photos",
        headers=headers,
        files=[("files", ("leaf.jpg", _jpeg_bytes(), "image/jpeg"))],
    ).json()[0]["id"]

    class FailingGateway:
        model_name = "failing-model"
        prompt_version = "plant-diagnosis-v3"
        demo_mode = False

        def analyze(self, *args, **kwargs):
            raise AIProviderError(
                "unavailable",
                http_status=503,
                error_type="provider_unavailable",
                request_id="req_failed_notification",
                response_ms=100,
            )

    monkeypatch.setattr(gateway_module, "ai_gateway", FailingGateway())
    job = client.post(
        "/api/v1/diagnoses/async",
        headers=headers,
        json={
            "plant_id": plant_id,
            "symptoms": "Leaves are curling",
            "damaged_part": "leaf",
            "photo_ids": [photo_id],
        },
    ).json()
    assert job["status"] == "failed"

    with SessionLocal() as db:
        note = db.scalar(select(UserNotification).where(UserNotification.kind == "diagnosis_failed"))
        assert note is not None
        assert note.deduplication_key == f"diagnosis_failed:{job['id']}"
        assert note.title == "Diagnosis failed"
        assert "Tomato" in note.body
        assert "Please try again later." in note.body
        # Уведомления о готовности при провале нет
        assert db.scalar(select(UserNotification).where(UserNotification.kind == "diagnosis_ready")) is None

    sent_messages = []
    monkeypatch.setattr(notification_service, "send_message",
                        lambda chat_id, text: sent_messages.append((chat_id, text)))
    with SessionLocal() as db:
        assert notification_service.deliver_pending_telegram_notifications(db, now=datetime.now(UTC)) == (1, 0)
    assert len(sent_messages) == 1
    assert "Diagnosis failed" in sent_messages[0][1]