import hashlib
import hmac
import json
import time
from collections import defaultdict, deque
from urllib.parse import parse_qsl

from fastapi import HTTPException

from app.config import settings

rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def prune_rate_buckets(window_sec: int = 60) -> None:
    now = time.monotonic()
    for key in list(rate_buckets.keys()):
        q = rate_buckets[key]
        while q and now - q[0] > window_sec:
            q.popleft()
        if not q:
            rate_buckets.pop(key, None)


def check_rate_limit(bucket_key: str, limit: int, window_sec: int = 60) -> None:
    now = time.monotonic()
    q = rate_buckets[bucket_key]
    while q and now - q[0] > window_sec:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Слишком много запросов, подождите минуту")
    q.append(now)
    if len(rate_buckets) > 256:
        prune_rate_buckets(window_sec)


def verify_init_data(init_data: str | None) -> dict:
    if not init_data:
        raise HTTPException(401, "Требуется запуск внутри Telegram")

    pairs = parse_qsl(init_data, keep_blank_values=True)
    data = dict(pairs)
    received_hash = data.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Отсутствует подпись")

    auth_date_raw = data.get("auth_date", "")
    if not auth_date_raw.isdigit():
        raise HTTPException(401, "Некорректный auth_date")
    age = int(time.time()) - int(auth_date_raw)
    if age < -60 or age > settings.init_data_ttl_sec:
        raise HTTPException(401, "Сессия устарела, переоткройте приложение")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(401, "Недействительная подпись Telegram")

    try:
        user = json.loads(data["user"])
        uid = int(user["id"])
    except Exception:
        raise HTTPException(401, "Некорректные данные пользователя")

    if settings.allowed_user_ids and uid not in settings.allowed_user_ids:
        raise HTTPException(403, "Доступ ограничен")

    return user
