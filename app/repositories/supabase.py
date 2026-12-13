import time
from urllib.parse import quote

from app import telegram_client
from app.config import scrub, settings


def _sb_headers(prefer: str | None = None) -> dict[str, str]:
    h = {
        "apikey": settings.supabase_key,
        "Content-Type": "application/json",
        "User-Agent": "stixy-backend/1.0",
    }
    if settings.supabase_key and not settings.supabase_key.startswith("sb_"):
        h["Authorization"] = f"Bearer {settings.supabase_key}"
    if prefer:
        h["Prefer"] = prefer
    return h


async def sb_request(method: str, path: str, *, prefer: str | None = None, json_body: object = None):
    client = telegram_client._require_client()
    url = f"{settings.supabase_url}/rest/v1/{path.lstrip('/')}"
    r = await client.request(method, url, headers=_sb_headers(prefer), json=json_body, timeout=15.0)
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {scrub(r.text[:240])}")
    if r.status_code == 204 or not r.content:
        return None
    return r.json()


async def sb_list_templates() -> list[dict]:
    if not settings.supabase_enabled:
        return []
    rows = await sb_request("GET", "stixy_templates?select=*&order=message_id.desc.nullslast,updated_at.desc")
    return rows if isinstance(rows, list) else []


async def sb_get_template(item_id: str) -> dict | None:
    if not settings.supabase_enabled:
        return None
    rows = await sb_request("GET", f"stixy_templates?id=eq.{quote(item_id, safe='')}&select=*&limit=1")
    return rows[0] if isinstance(rows, list) and rows else None


async def sb_upsert_template(row: dict) -> None:
    if not settings.supabase_enabled:
        return
    try:
        await sb_request(
            "POST",
            "stixy_templates?on_conflict=id",
            prefer="resolution=merge-duplicates,return=minimal",
            json_body=row,
        )
    except Exception as e:
        if "category" in str(e) and "category" in row:
            fallback = {k: v for k, v in row.items() if k != "category"}
            await sb_request(
                "POST",
                "stixy_templates?on_conflict=id",
                prefer="resolution=merge-duplicates,return=minimal",
                json_body=fallback,
            )
            return
        raise


async def sb_delete_template(item_id: str) -> None:
    if not settings.supabase_enabled:
        return
    await sb_request("DELETE", f"stixy_templates?id=eq.{quote(item_id, safe='')}")


class SupabaseBillingRepo:
    async def get_user_state(self, user_id: int) -> tuple[int, list[dict]]:
        u_rows = await sb_request("GET", f"stixy_users?user_id=eq.{user_id}&select=credits&limit=1")
        credits = int(u_rows[0]["credits"]) if u_rows else 0
        p_rows = await sb_request(
            "GET",
            f"stixy_user_packs?user_id=eq.{user_id}&select=short_name,title,pack_type&order=created_at.desc",
        )
        packs = [
            {"shortName": r["short_name"], "title": r["title"], "packType": r["pack_type"]}
            for r in (p_rows or [])
        ]
        return credits, packs

    async def has_pack(self, user_id: int, short_name_lower: str) -> bool:
        rows = await sb_request("GET", f"stixy_user_packs?user_id=eq.{user_id}&select=short_name")
        return any((r.get("short_name") or "").lower() == short_name_lower for r in (rows or []))

    async def create_invoice(self, payload: str, user_id: int, amount: int) -> None:
        now = int(time.time())
        await sb_request(
            "POST",
            "stixy_invoices",
            prefer="return=minimal",
            json_body={
                "payload": payload,
                "user_id": user_id,
                "amount": amount,
                "status": "pending",
                "created_at": now,
            },
        )

    async def check_pre_checkout(self, payload: str, user_id: int, currency: str, total_amount: int) -> bool:
        if currency != "XTR":
            return False
        rows = await sb_request(
            "GET",
            f"stixy_invoices?payload=eq.{quote(payload, safe='')}&select=user_id,amount,status&limit=1",
        )
        if not rows:
            return False
        row = rows[0]
        return int(row["user_id"]) == user_id and int(row["amount"]) == total_amount and row["status"] == "pending"

    async def mark_invoice_paid(self, payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
        if currency != "XTR" or not charge_id:
            return False
        res = await sb_request(
            "POST",
            "rpc/stixy_mark_invoice_paid",
            json_body={
                "p_payload": payload,
                "p_user_id": user_id,
                "p_currency": currency,
                "p_amount": total_amount,
                "p_charge_id": charge_id,
                "p_now": int(time.time()),
            },
        )
        return bool(res)

    async def grant_credits(self, user_id: int, count: int) -> int:
        res = await sb_request(
            "POST",
            "rpc/stixy_grant_credits",
            json_body={"p_user_id": user_id, "p_delta": count, "p_now": int(time.time())},
        )
        return int(res or 0)

    async def reserve_pack_credit(
        self, user_id: int, short_name: str, title: str, pack_type: str, *, now: int | None = None
    ) -> dict:
        ts = int(time.time()) if now is None else now
        try:
            rows = await sb_request(
                "POST",
                "rpc/stixy_reserve_pack_credit",
                json_body={
                    "p_user_id": user_id,
                    "p_short_name": short_name,
                    "p_title": title[:64],
                    "p_pack_type": pack_type,
                    "p_now": ts,
                },
            )
        except RuntimeError as e:
            if "RESERVATION_CONFLICT" in str(e):
                return {"ok": False, "is_paid": False, "reservation_id": None, "credits": 0, "conflict": True}
            raise
        row = rows[0] if isinstance(rows, list) and rows else {}
        return {
            "ok": bool(row.get("ok")),
            "is_paid": bool(row.get("is_paid")),
            "reservation_id": row.get("reservation_id"),
            "credits": int(row.get("credits") or 0),
            "conflict": bool(row.get("conflict")),
        }

    async def commit_pack_reservation(
        self, reservation_id: str, user_id: int, short_name: str, title: str, pack_type: str
    ) -> int:
        res = await sb_request(
            "POST",
            "rpc/stixy_commit_pack_reservation",
            json_body={
                "p_reservation_id": reservation_id,
                "p_user_id": user_id,
                "p_short_name": short_name,
                "p_title": title[:64],
                "p_pack_type": pack_type,
                "p_now": int(time.time()),
            },
        )
        return int(res or 0)

    async def refund_pack_reservation(self, reservation_id: str, user_id: int) -> bool:
        rows = await sb_request(
            "POST",
            "rpc/stixy_refund_pack_reservation",
            json_body={"p_reservation_id": reservation_id, "p_user_id": user_id, "p_now": int(time.time())},
        )
        row = rows[0] if isinstance(rows, list) and rows else {}
        return bool(row.get("refunded"))

    async def list_stale_reservations(self, cutoff_ts: int, limit: int = 50) -> list[dict]:
        rows = await sb_request(
            "POST",
            "rpc/stixy_list_stale_reservations",
            json_body={"p_cutoff": cutoff_ts, "p_limit": limit},
        )
        return rows if isinstance(rows, list) else []
