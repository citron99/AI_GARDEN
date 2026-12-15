from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models import Subscription, User
from app.schemas import BillingPlanRead, BillingRedirectRead, CheckoutCreate, SubscriptionRead
from app.services.billing_service import (
    BillingProviderError,
    create_checkout_session,
    create_portal_session,
    process_stripe_event,
    verify_stripe_signature,
)

router = APIRouter(prefix="/api/v1/billing", tags=["billing"])


def _billing_enabled() -> bool:
    return settings.billing_provider.strip().lower() == "stripe"


@router.get("/plans", response_model=list[BillingPlanRead])
def billing_plans() -> list[dict]:
    enabled = _billing_enabled()
    return [
        {
            "code": "free",
            "name": "Бесплатный",
            "monthly_amount": 0,
            "currency": settings.billing_currency,
            "features": [f"До {settings.free_diagnoses_per_month} диагностик в месяц", "История и календарь"],
            "checkout_available": False,
        },
        {
            "code": "pro",
            "name": "Pro",
            "monthly_amount": settings.billing_pro_monthly_cents,
            "currency": settings.billing_currency,
            "features": [f"До {settings.pro_diagnoses_per_month} диагностик в месяц", "Расширенная история"],
            "checkout_available": enabled,
        },
    ]


@router.get("/subscription", response_model=SubscriptionRead)
def current_subscription(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    subscription = db.scalar(select(Subscription).where(Subscription.user_id == user.id))
    if not subscription:
        return {
            "plan": "free",
            "status": "active",
            "current_period_end": None,
            "cancel_at_period_end": False,
            "can_manage": False,
            "billing_enabled": _billing_enabled(),
        }
    return {
        "plan": subscription.plan,
        "status": subscription.status,
        "current_period_end": subscription.current_period_end,
        "cancel_at_period_end": subscription.cancel_at_period_end,
        "can_manage": bool(subscription.provider_customer_id and _billing_enabled()),
        "billing_enabled": _billing_enabled(),
    }


@router.post("/checkout", response_model=BillingRedirectRead)
def checkout(
    payload: CheckoutCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not _billing_enabled():
        raise HTTPException(503, "Оплата пока не подключена")
    locked_user = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None:
        raise HTTPException(401, "Пользователь не найден")
    user = locked_user
    subscription = db.scalar(
        select(Subscription).where(Subscription.user_id == user.id).with_for_update()
    )
    if subscription and subscription.status in {"active", "trialing"}:
        raise HTTPException(409, "Подписка уже активна; используйте управление подпиской")
    if subscription is None:
        subscription = Subscription(user_id=user.id, plan="pro", provider="stripe", status="pending")
        db.add(subscription)
    if not subscription.checkout_idempotency_key:
        subscription.checkout_idempotency_key = f"checkout-{user.id}-{uuid4()}"
    db.commit()
    try:
        return {"url": create_checkout_session(user, subscription)}
    except BillingProviderError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/portal", response_model=BillingRedirectRead)
def portal(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not _billing_enabled():
        raise HTTPException(503, "Оплата пока не подключена")
    subscription = db.scalar(select(Subscription).where(Subscription.user_id == user.id))
    if not subscription or not subscription.provider_customer_id:
        raise HTTPException(404, "Платёжный профиль не найден")
    try:
        return {"url": create_portal_session(subscription)}
    except BillingProviderError as exc:
        raise HTTPException(503, str(exc)) from exc


@router.post("/stripe/webhook")
async def stripe_webhook(
    request: Request,
    stripe_signature: str | None = Header(default=None, alias="Stripe-Signature"),
    db: Session = Depends(get_db),
) -> dict:
    if not _billing_enabled():
        raise HTTPException(404, "Webhook не настроен")
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > settings.stripe_webhook_max_bytes:
        raise HTTPException(413, "Webhook слишком большой")
    raw_body = bytearray()
    async for chunk in request.stream():
        if len(raw_body) + len(chunk) > settings.stripe_webhook_max_bytes:
            raise HTTPException(413, "Webhook слишком большой")
        raw_body.extend(chunk)
    payload_bytes = bytes(raw_body)
    # Синхронные БД- и HTTP-вызовы уводим из event loop: подпись проверяется
    # и событие обрабатывается в рабочем потоке FastAPI.
    try:
        accepted = await run_in_threadpool(_process_webhook, db, payload_bytes, stripe_signature)
    except BillingProviderError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"received": True, "new_event": accepted}


def _process_webhook(
    db: Session, raw_body: bytes, stripe_signature: str | None
) -> bool:
    event = verify_stripe_signature(raw_body, stripe_signature)
    return process_stripe_event(db, event)
