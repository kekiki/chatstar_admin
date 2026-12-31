"""ChatStar's launch preset. Never invent SKUs or reset version ranges."""
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select, text, tuple_

from models import AppList, AppNewUserReward, Product, Task
from models.order import PayOrder
from models.task import AUDIENCE_HOST, AUDIENCE_USER, TYPE_ONLINE_DURATION
from product_economics import evaluate_product

DIAMOND_TIERS = {
    '099': (0.99, 700, 0), '499': (4.99, 3_600, 300), '999': (9.99, 7_200, 500),
    '1999': (19.99, 14_500, 1_000), '4999': (49.99, 37_000, 2_500),
}
VIP_DAYS = {'vip7': 7, 'vip30': 30}
USER_SIGNIN = (20, 30, 40, 50, 60, 70, 100)
HOST_SIGNIN = (10, 10, 10, 10, 10, 10, 60)
HOST_ONLINE_MINUTES = 30
HOST_ONLINE_REWARD = 20
WELCOME = dict(enabled=True, diamonds=150, call_cards=0, match_cards=1, chat_cards=0)
NO_EXTRAS = dict(channel_rewards={}, call_card_num=0, match_card_num=0, chat_card_num=0)


async def catalog(db, package):
    if not await db.scalar(select(AppList.id).where(AppList.package_name == package)):
        raise HTTPException(404, 'APP 不存在')
    return (await db.scalars(select(Product).where(Product.package_name == package)
                             .order_by(Product.type, Product.currency_price, Product.id))).all()


def eligible(p, tier):
    if not p.enabled or not p.sku or p.currency_code != 'USD':
        return False
    if tier in VIP_DAYS:
        return p.type == 2 and p.vip_days == VIP_DAYS[tier]
    return tier in DIAMOND_TIERS and p.type == 0


async def preview(db, package):
    products = await catalog(db, package)
    fields = ('id', 'sku', 'type', 'enabled', 'currency_code', 'currency_price', 'diamonds', 'reward_diamonds',
              'vip_days', 'channel_rewards', 'call_card_num', 'match_card_num', 'chat_card_num',
              'start_version', 'end_version')
    return {'tiers': DIAMOND_TIERS, 'vip_days': VIP_DAYS,
            'products': [dict((key, getattr(p, key)) for key in fields) |
                         {'eligible': [tier for tier in (*DIAMOND_TIERS, *VIP_DAYS) if eligible(p, tier)]}
                         for p in products],
            'welcome': WELCOME, 'user_signin': USER_SIGNIN, 'host_signin': HOST_SIGNIN,
            'host_online_minutes': HOST_ONLINE_MINUTES, 'host_online_reward': HOST_ONLINE_REWARD}


async def apply_launch_economy(db, package, selected, *, welcome, tasks):
    if not selected and not welcome and not tasks:
        raise HTTPException(422, '请选择要应用的档位或奖励')
    if len(set(selected.values())) != len(selected):
        raise HTTPException(422, '同一商品不能用于多个档位')
    products = {p.id: p for p in await catalog(db, package)}
    changes = []
    for tier, product_id in selected.items():
        p = products.get(product_id)
        if not p or not eligible(p, tier):
            raise HTTPException(409, f'商品 #{product_id} 不在目标 APP、未启用或与该档位类型不符')
        values = NO_EXTRAS | dict(diamonds=0, reward_diamonds=0)
        if tier in DIAMOND_TIERS:
            price, diamonds, bonus = DIAMOND_TIERS[tier]
            values |= dict(currency_price=price, diamonds=diamonds, reward_diamonds=bonus, vip_days=0, discount=100)
        if any(getattr(p, key) != value for key, value in values.items()):
            changes.append((p, values))

    if changes:
        # Older orders without a snapshot can still read these catalog rows.
        # Do not guess their original terms or mutate the affected catalog.
        legacy_order = await db.scalar(select(PayOrder.id).where(
            PayOrder.package_name == package, PayOrder.product_snapshot.is_(None),
            tuple_(PayOrder.sku, PayOrder.type).in_([(p.sku, p.type) for p, _ in changes]),
            (PayOrder.order_status.in_((0, 2)) |
             ((PayOrder.order_status == 1) & (PayOrder.pp_id == 1) & PayOrder.google_granted_diamonds.is_(None))),
        ).limit(1))
        if legacy_order is not None:
            raise HTTPException(409, '该 SKU 存在依赖原商品数据的旧订单。请先处理旧订单，或使用已登记的新 SKU 切换')
    diamond_changes = [(p, v) for p, v in changes if p.type == 0]
    if diamond_changes:
        config = (await db.execute(text('SELECT diamonds_per_usd, net_revenue_bps FROM host_settlement_config WHERE id = 1'))).mappings().first()
        if not config or not (config['diamonds_per_usd'] or 0) > 0 or not 0 < (config['net_revenue_bps'] or 0) <= 10_000:
            raise HTTPException(409, '请先核对钻石/USD 折算率及渠道净收入系数')
        for p, values in diamond_changes:
            proposed = SimpleNamespace(sku=p.sku, currency_code='USD', **values)
            worst = evaluate_product(proposed, diamonds_per_usd=config['diamonds_per_usd'],
                                     net_revenue_bps=config['net_revenue_bps'])['scenarios']['guild_recruiting']
            if worst['contribution_before_vip_cards'] < 0.135 * worst['net_payment']:
                raise HTTPException(409, f'{p.sku} 未达到 13.5% 的预估分成后留存门槛，请核对结算配置')
    for p, values in changes:
        for key, value in values.items():
            setattr(p, key, value)

    if welcome:
        reward = await db.get(AppNewUserReward, package)
        if reward is None:
            reward = AppNewUserReward(package_name=package)
            db.add(reward)
        for key, value in WELCOME.items():
            setattr(reward, key, value)
    if tasks:
        await apply_tasks(db)
    await db.flush()
    return {'products_changed': len(changes), 'welcome_applied': welcome, 'global_tasks_applied': tasks}


async def apply_tasks(db):
    # These tasks have no package column. Protect existing IDs and history, and
    # refuse ambiguous configurations rather than re-enabling or doubling rows.
    existing = (await db.scalars(select(Task).where(Task.audience.in_((AUDIENCE_USER, AUDIENCE_HOST)))
                                 .order_by(Task.id).with_for_update())).all()

    def configure(audience, category, diamonds, num, type_, name, matches=0):
        candidates = [t for t in existing if t.audience == audience and t.category == category and
                      (t.num == num if category == 0 else t.type == type_)]
        active = [t for t in candidates if t.status == 1]
        if len(active) > 1 or (not active and candidates):
            raise HTTPException(409, f'{name} 已存在重复或停用配置，请先在任务页核对')
        if active:
            task = active[0]
        else:
            task = Task(name=name, category=category, type=type_, audience=audience, sort=num, status=1)
            db.add(task)
        task.num, task.reward_diamonds = num, diamonds
        task.call_card_num, task.match_card_num, task.chat_card_num = 0, matches, 0

    for audience, rewards in ((AUDIENCE_USER, USER_SIGNIN), (AUDIENCE_HOST, HOST_SIGNIN)):
        for day, diamonds in enumerate(rewards, 1):
            configure(audience, 0, diamonds, day, 'signin', f'{audience} · Check-in day {day}',
                      int(audience == AUDIENCE_USER and day == 7))
    configure(AUDIENCE_HOST, 1, HOST_ONLINE_REWARD, HOST_ONLINE_MINUTES, TYPE_ONLINE_DURATION, 'Host · Daily online time')
