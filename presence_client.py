import asyncio
import logging

import httpx

from config import ADMIN_PRESENCE_API_BASE_URL

logger = logging.getLogger('uvicorn.error').getChild('admin_presence')

# Keep the status codes in sync with chatstar_api/app/online_status.py.
STATUS_LABELS = {
    0: ('在线', 'success'),
    1: ('离线', 'secondary'),
    2: ('直播中', 'info'),
    3: ('忙碌', 'warning'),
    4: ('推送可达', 'primary'),
}


async def _request_json(method: str, path: str, **kwargs) -> dict:
    if not ADMIN_PRESENCE_API_BASE_URL:
        return {}
    try:
        async with asyncio.timeout(2), httpx.AsyncClient(trust_env=False) as client:
            response = await client.request(method, f'{ADMIN_PRESENCE_API_BASE_URL}{path}', **kwargs)
            response.raise_for_status()
            payload = response.json()
            return payload if isinstance(payload, dict) else {}
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError) as exc:
        logger.warning('Admin presence lookup failed (%s)', type(exc).__name__)
        return {}


async def get_online_statuses(user_ids: list[int | None]) -> dict[int, tuple[str, str]]:
    valid_ids = [uid for uid in user_ids if uid is not None and 0 < uid <= 2_147_483_647]
    if not valid_ids:
        return {}
    payload = await _request_json('POST', '/api/presence', json={'user_ids': valid_ids})
    statuses = payload.get('statuses')
    if not isinstance(statuses, dict):
        return {}
    return {
        uid: STATUS_LABELS[code]
        for uid in valid_ids
        if type(code := statuses.get(str(uid))) is int and code in STATUS_LABELS
    }


async def get_presence_summary(package: str, country: str) -> dict[str, int]:
    payload = await _request_json('GET', '/api/presence/summary', params={'package': package, 'country': country})
    return {
        key: count for key in ('online_users', 'online_anchors', 'matchable', 'callable', 'paid_callable')
        if type(count := payload.get(key)) is int and count >= 0
    }
