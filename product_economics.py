"""Conservative SKU economics checks used by the admin catalog preview.

This module deliberately does not mutate products. It gives operations a deterministic
worst-case contribution estimate before a SKU is enabled. Card fulfilment and VIP
benefits are flagged as unpriced inputs instead of being guessed.
"""
from decimal import Decimal, ROUND_HALF_UP

SCENARIOS = {
    "personal_regular": (6000, 0, "个人主播常规期"),
    "personal_recruiting": (7000, 0, "个人主播招募期"),
    "guild_regular": (6000, 1000, "公会主播常规期"),
    "guild_recruiting": (7000, 1000, "公会主播招募期"),
}


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def evaluate_product(product, *, diamonds_per_usd: int, net_revenue_bps: int = 10_000) -> dict:
    """Return a worst-case contribution estimate for one product.

    ``net_revenue_bps`` is the existing platform settlement factor. Product
    revenue and host/guild costs use the same factor so a payment fee is never
    accidentally applied only to one side of the ledger.
    """
    if not diamonds_per_usd or diamonds_per_usd <= 0:
        raise ValueError("diamonds_per_usd must be positive")
    if not 0 <= net_revenue_bps <= 10_000:
        raise ValueError("net_revenue_bps must be between 0 and 10000")

    price = Decimal(str(product.currency_price or 0))
    base_diamonds = max(0, int(product.diamonds or 0))
    channel_rewards = product.channel_rewards or {}
    max_channel_reward = max((int(v or 0) for v in channel_rewards.values()), default=0)
    # Google Play has a dedicated field; external channels can override it with
    # their configured reward. Use the largest channel bonus for a safe preview.
    bonus_diamonds = max(0, int(product.reward_diamonds or 0), max_channel_reward)
    total_diamonds = base_diamonds + bonus_diamonds
    net_factor = Decimal(net_revenue_bps) / Decimal(10_000)
    net_payment = price * net_factor
    diamond_value = Decimal(total_diamonds) / Decimal(diamonds_per_usd)
    warnings = []
    if any(int(getattr(product, field, 0) or 0) > 0 for field in ("call_card_num", "match_card_num", "chat_card_num")):
        warnings.append("卡片成本未计入；通话卡和匹配卡用于有效真人通话时会计入主播收益，请单独核算核销成本")
    if int(product.vip_days or 0) > 0:
        warnings.append("VIP权益成本未计入；请补充支付渠道和权益成本后再判定盈利")

    scenarios = {}
    for key, (host_bps, guild_bps, label) in SCENARIOS.items():
        payout = diamond_value * Decimal(host_bps + guild_bps) / Decimal(10_000) * net_factor
        contribution = net_payment - payout
        scenarios[key] = {
            "label": label,
            "host_share_bps": host_bps,
            "guild_share_bps": guild_bps,
            "net_payment": _money(net_payment),
            "host_and_guild_cost": _money(payout),
            "contribution_before_vip_cards": _money(contribution),
            "safe": contribution > 0 and not warnings,
        }

    return {
        "sku": product.sku,
        "currency_code": product.currency_code or "USD",
        "price": _money(price),
        "base_diamonds": base_diamonds,
        "bonus_diamonds": bonus_diamonds,
        "total_diamonds": total_diamonds,
        "diamonds_per_usd": diamonds_per_usd,
        "net_revenue_bps": net_revenue_bps,
        "warnings": warnings,
        "scenarios": scenarios,
    }
