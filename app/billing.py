import asyncio
import time
import uuid

from app import telegram_client
from app.config import logger, scrub, settings
from app.models import TelegramAPIError
from app.repositories.base import BillingRepository
from app.repositories.sqlite import SqliteBillingRepo
from app.repositories.supabase import SupabaseBillingRepo

billing_repo: BillingRepository | None = None
_supabase_repo = SupabaseBillingRepo()
_sqlite_repo = SqliteBillingRepo()


def validate_storage_config() -> None:
    if (settings.space_host or settings.app_env == "production") and not settings.supabase_enabled and not settings.allow_sqlite_fallback:
        raise RuntimeError(
            "Supabase is required in production (set SUPABASE_URL and SUPABASE_SECRET_KEY / SUPABASE_SERVICE_ROLE_KEY, or ALLOW_SQLITE_FALLBACK=1 for dev)"
        )


def get_billing_repo() -> BillingRepository:
    if billing_repo is not None:
        return billing_repo
    return _supabase_repo if settings.supabase_enabled else _sqlite_repo


async def db_get_user_state(user_id: int) -> tuple[int, list[dict]]:
    return await get_billing_repo().get_user_state(user_id)


async def db_has_pack(user_id: int, short_name_lower: str) -> bool:
    return await get_billing_repo().has_pack(user_id, short_name_lower)


async def db_create_invoice(payload: str, user_id: int, amount: int) -> None:
    await get_billing_repo().create_invoice(payload, user_id, amount)


async def db_check_pre_checkout(payload: str, user_id: int, currency: str, total_amount: int) -> bool:
    return await get_billing_repo().check_pre_checkout(payload, user_id, currency, total_amount)


async def db_mark_invoice_paid(payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
    return await get_billing_repo().mark_invoice_paid(payload, user_id, currency, total_amount, charge_id)


async def db_grant_credits(user_id: int, count: int) -> int:
    return await get_billing_repo().grant_credits(user_id, count)


async def create_stars_invoice_link(user_id: int, pack_title: str) -> str:
    payload = f"stixy:{user_id}:{uuid.uuid4().hex[:16]}"
    await db_create_invoice(payload, user_id, settings.pack_price_stars)
    clean_title = (pack_title or "Мой стикерпак").strip()[:32]
    url = await telegram_client.tg(
        "createInvoiceLink",
        json={
            "title": "Стикерпак Stixy",
            "description": f"Создание пака «{clean_title}» любого размера. Добавление следующих стикеров в этот пак — бесплатно.",
            "payload": payload,
            "provider_token": "",
            "currency": "XTR",
            "prices": [{"label": "1 стикерпак", "amount": settings.pack_price_stars}],
        },
    )
    return str(url)


async def reconcile_stale_reservations(ttl_sec: int | None = None) -> int:
    ttl = settings.reservation_ttl_sec if ttl_sec is None else ttl_sec
    repo = get_billing_repo()
    cutoff = int(time.time()) - ttl
    stale = await repo.list_stale_reservations(cutoff, limit=50)
    processed = 0
    for row in stale:
        res_id = str(row["id"])
        uid = int(row["user_id"])
        short_name = str(row["short_name"])
        title = str(row.get("title") or "Мои стикеры")
        pack_type = str(row.get("pack_type") or "emoji")
        try:
            await telegram_client.tg("getStickerSet", json={"name": short_name})
            await repo.commit_pack_reservation(res_id, uid, short_name, title, pack_type)
            processed += 1
        except TelegramAPIError as e:
            if "STICKERSET_INVALID" in str(e).upper():
                await repo.refund_pack_reservation(res_id, uid)
                processed += 1
        except Exception as e:
            logger.warning("Reservation reconcile warning: %s", scrub(str(e)))
    return processed


async def reconciliation_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await reconcile_stale_reservations()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Reconciliation loop error: %s", scrub(str(e)))
