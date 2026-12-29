from fastapi import HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

PAGE_SIZE_OPTIONS = (10, 20, 50, 100)


def resolve_page_size(page_size=10, custom_page_size=None, default=10):
    """Convert the UI page-size value to an integer or None (all rows)."""
    value = default if page_size in (None, "") else page_size
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"all", "全部"}:
            return None
        if normalized == "custom":
            value = custom_page_size
    try:
        size = int(value)
    except (TypeError, ValueError):
        raise HTTPException(422, "每页显示条数必须是 10、20、50、100、全部或正整数")
    if size < 1:
        raise HTTPException(422, "每页显示条数必须是正整数")
    return size


def get_page_params(page=1, page_size=10, custom_page_size=None):
    try:
        page = max(1, int(page))
    except (TypeError, ValueError):
        raise HTTPException(422, "页码必须是正整数")
    page_size = resolve_page_size(page_size, custom_page_size)
    # "全部" always represents one logical page.
    if page_size is None:
        return 1, None, 0
    return page, page_size, (page - 1) * page_size


async def paginate_query(db: AsyncSession, query, offset, page_size):
    count_stmt = select(func.count()).select_from(query.order_by(None).subquery())
    total_result = await db.execute(count_stmt)
    total = total_result.scalar_one()

    if page_size is None:
        page = 1
        page_stmt = query
    else:
        page = offset // page_size + 1
        page_stmt = query.limit(page_size).offset(offset)
    result = await db.execute(page_stmt)
    data = result.scalars().all()

    total_page = 1 if page_size is None else (total + page_size - 1) // page_size
    return {
        "list": data,
        "page": page,
        "page_size": page_size,
        "page_size_value": "all" if page_size is None else str(page_size),
        "total": total,
        "total_pages": total_page,
    }
