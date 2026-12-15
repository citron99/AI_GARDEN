import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Barrier, Lock

import pytest
from PIL import Image
from sqlalchemy import select

from app.config import settings
from app.database import SessionLocal, engine
from app.models import (
    AccountDeletionRequest,
    BillingEvent,
    StorageDeletionOutbox,
    Subscription,
    User,
)


def register(client, email="billing@example.com"):
    response = client.post("/api/v1/auth/register", json={
        "email": email,
        "name": "Плательщик",
        "password": "strong-password",
        "region": "Riga",
    })
    assert response.status_code == 201
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def signed_payload(event: dict, secret: str, timestamp: int | None = None) -> tuple[bytes, str]:
    timestamp = timestamp or int(time.time())
    payload = json.dumps(event, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return payload, f"t={timestamp},v1={signature}"


def image_bytes() -> bytes:
    output = BytesIO()
    Image.new("RGB", (32, 32), color=(46, 139, 87)).save(output, format="JPEG")
    return output.getvalue()


def test_billing_disabled_has_safe_free_plan(client):
    headers = register(client)
    plans = client.get("/api/v1/billing/plans")
    assert plans.status_code == 200
    assert [plan["code"] for plan in plans.json()] == ["free", "pro"]
    assert plans.json()[1]["checkout_available"] is False
    subscription = client.get("/api/v1/billing/subscription", headers=headers).json()
    assert subscription["plan"] == "free"
    assert subscription["billing_enabled"] is False
    assert client.post(
        "/api/v1/billing/checkout", headers=headers, json={"plan": "pro"}
    ).status_code == 503
    assert client.post("/api/v1/billing/stripe/webhook", content=b"{}").status_code == 404


def test_signed_webhook_activates_subscription_once(client, monkeypatch):
    headers = register(client, "stripe-user@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    secret = "whsec_test-signing-secret"
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_not-called")
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")

    event = {
        "id": "evt_subscription_active",
        "type": "customer.subscription.updated",
        "created": int(time.time()),
        "data": {"object": {
            "id": "sub_123",
            "customer": "cus_123",
            "metadata": {"user_id": str(user_id)},
            "status": "active",
            "current_period_end": int(time.time()) + 86400,
            "cancel_at_period_end": False,
            "items": {"data": [{"price": {"id": "price_pro_test"}}]},
        }},
    }
    payload, signature = signed_payload(event, secret)
    response = client.post(
        "/api/v1/billing/stripe/webhook",
        content=payload,
        headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert response.json() == {"received": True, "new_event": True}
    duplicate = client.post(
        "/api/v1/billing/stripe/webhook",
        content=payload,
        headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
    )
    assert duplicate.json() == {"received": True, "new_event": False}
    status = client.get("/api/v1/billing/subscription", headers=headers).json()
    assert status["plan"] == "pro"
    assert status["status"] == "active"
    assert status["can_manage"] is True
    monkeypatch.setattr(settings, "free_diagnoses_per_month", 0)
    monkeypatch.setattr(settings, "pro_diagnoses_per_month", 1)
    garden = client.post("/api/v1/gardens", headers=headers, json={"name": "Pro сад"}).json()
    plant = client.post("/api/v1/plants", headers=headers, json={
        "garden_id": garden["id"], "name": "Томат", "growing_place": "greenhouse",
    }).json()
    photo = client.post(
        f"/api/v1/plants/{plant['id']}/photos", headers=headers,
        files=[("files", ("leaf.jpg", image_bytes(), "image/jpeg"))],
    ).json()[0]
    diagnosis_payload = {
        "plant_id": plant["id"],
        "symptoms": "Нижние листья начали желтеть неделю назад",
        "damaged_part": "leaf",
        "photo_ids": [photo["id"]],
    }
    assert client.post("/api/v1/diagnoses", headers=headers, json=diagnosis_payload).status_code == 202
    assert client.post("/api/v1/diagnoses", headers=headers, json=diagnosis_payload).status_code == 429
    with SessionLocal() as db:
        subscription = db.scalar(select(Subscription).where(Subscription.user_id == user_id))
        assert subscription.provider_customer_id == "cus_123"
        assert db.query(BillingEvent).count() == 1

    bad = client.post(
        "/api/v1/billing/stripe/webhook",
        content=payload,
        headers={"Stripe-Signature": f"t={int(time.time())},v1=bad"},
    )
    assert bad.status_code == 400

    for suffix, created in (("older", event["created"] - 60), ("equal", event["created"])):
        stale_event = {
            **event,
            "id": f"evt_subscription_{suffix}",
            "created": created,
            "data": {"object": {
                **event["data"]["object"],
                "status": "past_due",
                "cancel_at_period_end": True,
            }},
        }
        stale_payload, stale_signature = signed_payload(stale_event, secret)
        assert client.post(
            "/api/v1/billing/stripe/webhook", content=stale_payload,
            headers={"Stripe-Signature": stale_signature},
        ).status_code == 200
        status = client.get("/api/v1/billing/subscription", headers=headers).json()
        assert status["status"] == "active"
        assert status["cancel_at_period_end"] is False
        with SessionLocal() as db:
            stored_event = db.scalar(select(BillingEvent).where(
                BillingEvent.provider_event_id == stale_event["id"]
            ))
            assert stored_event is not None and stored_event.processed is False


def test_webhook_rejects_old_signature_and_unknown_price(client, monkeypatch):
    headers = register(client, "old-signature@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    secret = "whsec_another-test-secret"
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_expected")
    event = {
        "id": "evt_wrong_price",
        "type": "customer.subscription.created",
        "data": {"object": {
            "id": "sub_wrong",
            "customer": "cus_wrong",
            "metadata": {"user_id": str(user_id)},
            "status": "active",
            "items": {"data": [{"price": {"id": "price_other"}}]},
        }},
    }
    old_payload, old_signature = signed_payload(event, secret, int(time.time()) - 1000)
    assert client.post(
        "/api/v1/billing/stripe/webhook", content=old_payload,
        headers={"Stripe-Signature": old_signature},
    ).status_code == 400
    payload, signature = signed_payload(event, secret)
    assert client.post(
        "/api/v1/billing/stripe/webhook", content=payload,
        headers={"Stripe-Signature": signature},
    ).status_code == 200
    assert client.get("/api/v1/billing/subscription", headers=headers).json()["status"] == "unsupported_price"


def test_checkout_and_portal_use_server_side_subscription_data(client, monkeypatch):
    import app.billing as billing_module

    headers = register(client, "checkout@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_server_controlled")
    monkeypatch.setattr(
        billing_module,
        "create_checkout_session",
        lambda user, subscription: "https://checkout.stripe.test/session",
    )
    checkout = client.post(
        "/api/v1/billing/checkout",
        headers=headers,
        json={"plan": "pro", "price_id": "price_attacker_controlled"},
    )
    assert checkout.status_code == 200
    assert checkout.json()["url"].startswith("https://")
    assert client.post(
        "/api/v1/billing/checkout", headers=headers, json={"plan": "enterprise"}
    ).status_code == 422

    with SessionLocal() as db:
        subscription = db.scalar(select(Subscription).where(Subscription.user_id == user_id))
        if subscription is None:
            subscription = Subscription(user_id=user_id, plan="pro", provider="stripe")
            db.add(subscription)
        subscription.provider_customer_id = "cus_portal"
        subscription.provider_subscription_id = "sub_portal"
        subscription.status = "active"
        db.commit()
    assert client.post(
        "/api/v1/billing/checkout", headers=headers, json={"plan": "pro"}
    ).status_code == 409
    monkeypatch.setattr(
        billing_module,
        "create_portal_session",
        lambda subscription: "https://billing.stripe.test/portal",
    )
    assert client.post("/api/v1/billing/portal", headers=headers).json()["url"].startswith("https://")


def test_checkout_retries_reuse_key_and_completed_session_allows_rotation(client, monkeypatch):
    from app.services import billing_service

    headers = register(client, "checkout-retry@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    keys = []

    def create_session(path, data, idempotency_key=None):
        keys.append(idempotency_key)
        return {"url": "https://checkout.stripe.test/session"}

    monkeypatch.setattr(billing_service, "_stripe_post", create_session)
    for _ in range(2):
        assert client.post(
            "/api/v1/billing/checkout", headers=headers, json={"plan": "pro"}
        ).status_code == 200
    assert len(keys) == 2 and keys[0] == keys[1]

    with SessionLocal() as db:
        subscription = db.scalar(select(Subscription).where(Subscription.user_id == user_id))
        assert subscription is not None
        session_created = int(time.time()) - 120
        assert billing_service.process_stripe_event(db, {
            "id": "evt_subscription_before_checkout",
            "type": "customer.subscription.created",
            "created": session_created + 60,
            "data": {"object": {
                "id": "sub_checkout_retry",
                "customer": "cus_checkout_retry",
                "status": "incomplete",
                "metadata": {"user_id": str(user_id)},
                "items": {"data": [{
                    "price": {"id": "price_pro_test"},
                    "current_period_end": session_created + 86400,
                }]},
            }},
        }) is True
        assert billing_service.process_stripe_event(db, {
            "id": "evt_checkout_key_rotation",
            "type": "checkout.session.completed",
            "created": session_created + 60,
            "data": {"object": {
                "mode": "subscription",
                "created": session_created,
                "customer": "cus_checkout_retry",
                "subscription": "sub_checkout_retry",
                "metadata": {"user_id": str(user_id)},
            }},
        }) is True
        assert subscription.checkout_idempotency_key is None

    assert client.post(
        "/api/v1/billing/checkout", headers=headers, json={"plan": "pro"}
    ).status_code == 200
    assert keys[-1] != keys[0]


def test_cancel_subscription_reports_missing_and_rejects_provider_failure(monkeypatch):
    from types import SimpleNamespace

    from app.services import billing_service

    status_code = 404
    monkeypatch.setattr(
        billing_service.httpx, "delete",
        lambda *args, **kwargs: SimpleNamespace(status_code=status_code),
    )
    assert billing_service.cancel_stripe_subscription("sub_missing", 1) is False
    status_code = 503
    with pytest.raises(billing_service.BillingProviderError):
        billing_service.cancel_stripe_subscription("sub_broken", 1)


def test_paid_account_deletion_waits_for_stripe_webhook(client, monkeypatch):
    import app.routers.users as users_module

    headers = register(client, "delete-paid@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        db.add(Subscription(
            user_id=user_id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_delete",
            provider_subscription_id="sub_delete",
            status="active",
        ))
        db.commit()

    cancellations = []
    monkeypatch.setattr(
        users_module,
        "cancel_stripe_subscription",
        lambda subscription_id, deleted_user_id: cancellations.append(
            (subscription_id, deleted_user_id)
        ),
    )
    requested = client.request(
        "DELETE", "/api/v1/users/me", headers=headers,
        json={"password": "strong-password"},
    )
    assert requested.status_code == 202
    assert requested.json()["status"] == "awaiting_subscription_cancellation"
    assert cancellations == [("sub_delete", user_id)]
    assert client.get("/api/v1/users/me", headers=headers).status_code == 401
    with SessionLocal() as db:
        assert db.get(User, user_id) is not None
        deletion = db.scalar(select(AccountDeletionRequest).where(
            AccountDeletionRequest.user_id == user_id,
        ))
        assert deletion.status == "awaiting_webhook"
        assert deletion.attempts == 1

    secret = "whsec_account-deletion-test"
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    event = {
        "id": "evt_subscription_deleted",
        "type": "customer.subscription.deleted",
        "created": int(time.time()),
        "data": {"object": {
            "id": "sub_delete",
            "customer": "cus_delete",
            "status": "canceled",
            "items": {"data": [{"price": {"id": "price_pro_test"}}]},
        }},
    }
    payload, signature = signed_payload(event, secret)
    webhook = client.post(
        "/api/v1/billing/stripe/webhook", content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert webhook.status_code == 200
    with SessionLocal() as db:
        assert db.get(User, user_id) is None
        assert db.scalar(select(StorageDeletionOutbox.id)) is None


def test_missing_stripe_subscription_allows_immediate_account_deletion(client, monkeypatch):
    import app.routers.users as users_module

    headers = register(client, "delete-missing-subscription@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        db.add(Subscription(
            user_id=user_id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_missing",
            provider_subscription_id="sub_missing",
            status="active",
        ))
        db.commit()
    monkeypatch.setattr(
        users_module, "cancel_stripe_subscription",
        lambda subscription_id, deleted_user_id: False,
    )
    response = client.request(
        "DELETE", "/api/v1/users/me", headers=headers,
        json={"password": "strong-password"},
    )
    assert response.status_code == 204
    with SessionLocal() as db:
        assert db.get(User, user_id) is None
        assert db.scalar(select(Subscription).where(Subscription.user_id == user_id)) is None
        assert db.scalar(select(AccountDeletionRequest).where(
            AccountDeletionRequest.user_id == user_id
        )) is None
        assert db.scalar(select(StorageDeletionOutbox.id)) is None


def test_deleted_event_for_other_subscription_does_not_touch_current_one(client, monkeypatch):
    headers = register(client, "multi-subscription@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        db.add(Subscription(
            user_id=user_id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_multi",
            provider_subscription_id="sub_current",
            status="active",
        ))
        db.commit()

    secret = "whsec_multi-subscription-test"
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    event = {
        "id": "evt_deleted_previous_subscription",
        "type": "customer.subscription.deleted",
        "created": int(time.time()),
        "data": {"object": {
            "id": "sub_previous",
            "customer": "cus_multi",
            "status": "canceled",
            "items": {"data": [{"price": {"id": "price_pro_test"}}]},
        }},
    }
    payload, signature = signed_payload(event, secret)
    webhook = client.post(
        "/api/v1/billing/stripe/webhook", content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert webhook.status_code == 200
    with SessionLocal() as db:
        subscription = db.scalar(select(Subscription).where(Subscription.user_id == user_id))
        assert subscription.status == "active"
        assert subscription.provider_subscription_id == "sub_current"
        event_row = db.scalar(select(BillingEvent).where(
            BillingEvent.provider_event_id == "evt_deleted_previous_subscription",
        ))
        assert event_row is not None and not event_row.processed


def test_late_old_checkout_completion_does_not_replace_current_subscription():
    from app.services.billing_service import process_stripe_event

    now = datetime.now(UTC)
    with SessionLocal() as db:
        user = User(email="old-checkout@example.com", name="Payer", password_hash="unused")
        db.add(user)
        db.flush()
        db.add(Subscription(
            user_id=user.id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_current",
            provider_subscription_id="sub_current",
            status="active",
            last_event_created_at=now,
        ))
        db.commit()
        user_id = user.id

    with SessionLocal() as db:
        assert process_stripe_event(db, {
            "id": "evt_late_old_checkout",
            "type": "checkout.session.completed",
            "created": int(now.timestamp()) + 60,
            "data": {"object": {
                "mode": "subscription",
                "created": int((now - timedelta(hours=1)).timestamp()),
                "customer": "cus_current",
                "subscription": "sub_old",
                "metadata": {"user_id": str(user_id)},
            }},
        }) is True
        subscription = db.scalar(select(Subscription).where(Subscription.user_id == user_id))
        assert subscription.provider_customer_id == "cus_current"
        assert subscription.provider_subscription_id == "sub_current"
        event = db.scalar(select(BillingEvent).where(
            BillingEvent.provider_event_id == "evt_late_old_checkout"
        ))
        assert event is not None and event.processed is False


def test_equal_timestamp_invoice_failure_does_not_replace_current_status():
    from app.services.billing_service import process_stripe_event

    timestamp = int(time.time())
    now = datetime.fromtimestamp(timestamp, UTC)
    with SessionLocal() as db:
        user = User(email="equal-invoice@example.com", name="Payer", password_hash="unused")
        db.add(user)
        db.flush()
        subscription = Subscription(
            user_id=user.id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_equal_invoice",
            provider_subscription_id="sub_equal_invoice",
            status="active",
            last_event_created_at=now,
        )
        db.add(subscription)
        db.commit()
        assert process_stripe_event(db, {
            "id": "evt_equal_invoice_failure",
            "type": "invoice.payment_failed",
            "created": timestamp,
            "data": {"object": {
                "customer": "cus_equal_invoice",
                "subscription": "sub_equal_invoice",
            }},
        }) is True
        assert subscription.status == "active"
        event = db.scalar(select(BillingEvent).where(
            BillingEvent.provider_event_id == "evt_equal_invoice_failure"
        ))
        assert event is not None and event.processed is False


def test_webhook_enforces_size_while_streaming_and_accepts_exact_limit(client, monkeypatch):
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_max_bytes", 32)
    declared = client.post(
        "/api/v1/billing/stripe/webhook",
        content=b"{}",
        headers={"Content-Length": "1024"},
    )
    assert declared.status_code == 413

    consumed = []
    messages = iter((
        (b"{", True),
        (b"x" * 32, True),
        (b"this chunk must not be read", False),
    ))

    async def receive():
        body, more_body = next(messages)
        consumed.append(body)
        return {"type": "http.request", "body": body, "more_body": more_body}

    import asyncio

    from fastapi import HTTPException, Request

    from app.billing import stripe_webhook

    request = Request({
        "type": "http",
        "method": "POST",
        "path": "/api/v1/billing/stripe/webhook",
        "headers": [],
    }, receive)
    with pytest.raises(HTTPException) as error:
        asyncio.run(stripe_webhook(request))
    assert error.value.status_code == 413
    assert consumed == [b"{", b"x" * 32]

    secret = "whsec_exact-limit-test"
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    payload, signature = signed_payload({
        "id": "evt_exact_limit",
        "type": "unsupported.event",
        "created": int(time.time()),
        "data": {"object": {}},
    }, secret)
    monkeypatch.setattr(settings, "stripe_webhook_max_bytes", len(payload))
    exact = client.post(
        "/api/v1/billing/stripe/webhook", content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert exact.status_code == 200
    assert exact.json() == {"received": True, "new_event": True}


def test_non_duplicate_integrity_error_is_not_acknowledged(client, monkeypatch):
    from app.services import billing_service

    headers = register(client, "billing-integrity@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        db.add(Subscription(user_id=user_id, plan="pro", provider="stripe", status="pending"))
        db.commit()

    def violate_subscription_uniqueness(db, obj):
        db.add(Subscription(user_id=user_id, plan="pro", provider="stripe", status="pending"))
        return None

    monkeypatch.setattr(billing_service, "_upsert_subscription", violate_subscription_uniqueness)
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", "whsec_integrity-test")
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_not-called")
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    payload, signature = signed_payload({
        "id": "evt_non_duplicate_integrity",
        "type": "customer.subscription.updated",
        "created": int(time.time()),
        "data": {"object": {"id": "sub_integrity", "metadata": {"user_id": str(user_id)}}},
    }, "whsec_integrity-test")
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as error_client:
        response = error_client.post(
            "/api/v1/billing/stripe/webhook", content=payload,
            headers={"Stripe-Signature": signature},
        )
    assert response.status_code == 500
    with SessionLocal() as db:
        assert db.scalar(select(BillingEvent).where(
            BillingEvent.provider_event_id == "evt_non_duplicate_integrity"
        )) is None


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Требуется PostgreSQL FOR UPDATE")
def test_postgres_concurrent_checkout_uses_one_idempotency_key(client, monkeypatch):
    from app.services import billing_service

    headers = register(client, "postgres-checkout-race@example.com")
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    both_requests_released_db_lock = Barrier(2)
    keys = []
    keys_lock = Lock()

    def create_session(path, data, idempotency_key=None):
        with keys_lock:
            keys.append(idempotency_key)
        both_requests_released_db_lock.wait(timeout=10)
        return {"url": "https://checkout.stripe.test/session"}

    monkeypatch.setattr(billing_service, "_stripe_post", create_session)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(
            lambda _: client.post(
                "/api/v1/billing/checkout", headers=headers, json={"plan": "pro"}
            ),
            range(2),
        ))
    assert [response.status_code for response in responses] == [200, 200]
    assert len(keys) == 2 and keys[0] == keys[1]


@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="Требуется конкурентный PostgreSQL")
def test_postgres_concurrent_duplicate_event_is_reserved_once():
    from app.services.billing_service import process_stripe_event

    event = {
        "id": "evt_postgres_duplicate_race",
        "type": "unsupported.event",
        "created": int(time.time()),
        "data": {"object": {}},
    }
    start = Barrier(2)

    def process():
        with SessionLocal() as db:
            start.wait(timeout=10)
            return process_stripe_event(db, event)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = sorted(pool.map(lambda _: process(), range(2)))
    assert results == [False, True]
    with SessionLocal() as db:
        assert db.query(BillingEvent).count() == 1


def test_subscription_deleted_event_does_not_finalize_unrelated_request(client, monkeypatch):
    headers = register(client, "swapped-subscription@example.com")
    user_id = client.get("/api/v1/users/me", headers=headers).json()["id"]
    with SessionLocal() as db:
        db.add(Subscription(
            user_id=user_id,
            plan="pro",
            provider="stripe",
            provider_customer_id="cus_swapped",
            provider_subscription_id="sub_current",
            status="active",
        ))
        db.add(AccountDeletionRequest(
            user_id=user_id,
            provider_subscription_id="sub_other",
            status="awaiting_webhook",
        ))
        db.commit()

    secret = "whsec_swapped-subscription-test"
    monkeypatch.setattr(settings, "billing_provider", "stripe")
    monkeypatch.setattr(settings, "stripe_webhook_secret", secret)
    monkeypatch.setattr(settings, "stripe_price_pro_monthly", "price_pro_test")
    event = {
        "id": "evt_deleted_current_subscription",
        "type": "customer.subscription.deleted",
        "created": int(time.time()),
        "data": {"object": {
            "id": "sub_current",
            "customer": "cus_swapped",
            "status": "canceled",
            "items": {"data": [{"price": {"id": "price_pro_test"}}]},
        }},
    }
    payload, signature = signed_payload(event, secret)
    webhook = client.post(
        "/api/v1/billing/stripe/webhook", content=payload,
        headers={"Stripe-Signature": signature},
    )
    assert webhook.status_code == 200
    with SessionLocal() as db:
        assert db.get(User, user_id) is not None
        deletion = db.scalar(select(AccountDeletionRequest).where(
            AccountDeletionRequest.user_id == user_id,
        ))
        assert deletion.status == "awaiting_webhook"
