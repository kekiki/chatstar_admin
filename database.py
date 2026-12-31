from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.orm import declarative_base
from urllib.parse import urlencode, parse_qsl, urlparse, urlunparse
from config import DATABASE_URL


def build_async_engine_url(database_url: str):
    """Convert a sync PostgreSQL URL to asyncpg format and normalize SSL args."""
    async_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    parsed = urlparse(async_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    connect_args = {}

    # asyncpg connect() does not accept sslmode/channel_binding directly.
    # Convert common Neon SSL parameters into supported connect args.
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if sslmode in ("require", "verify-ca", "verify-full"):
        connect_args["ssl"] = True
    elif sslmode == "disable":
        connect_args["ssl"] = False

    cleaned_url = urlunparse(parsed._replace(query=urlencode(query)))
    return cleaned_url, connect_args


ASYNC_DATABASE_URL, ASYNC_CONNECT_ARGS = build_async_engine_url(DATABASE_URL)

# 内置连接池配置（适配Neon休眠，控制连接数省CU）
engine = create_async_engine(
    ASYNC_DATABASE_URL,
    connect_args=ASYNC_CONNECT_ARGS,
    pool_size=3,        # 常驻连接
    max_overflow=8,     # 峰值额外连接
    pool_recycle=300,   # 5分钟回收闲置连接，解决Neon断开
    echo=False
)

# 会话工厂，自动从池拿连接、用完归还
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False
)

# 所有表的父类
Base = declarative_base()

_tables_initialized = False

def _upgrade_media_playback(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_medias')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name, definition in {
        'object_key': 'VARCHAR',
        'private_storage': 'BOOLEAN NOT NULL DEFAULT FALSE',
        'album_position': 'INTEGER',
    }.items():
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_medias ADD COLUMN{guard} {name} {definition}'))


def _upgrade_user_app_version(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for name, definition in {
        'last_app_version': 'VARCHAR(64)',
        'last_app_build_number': 'VARCHAR(64)',
        'last_app_version_reported_at': 'BIGINT',
    }.items():
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} {name} {definition}'))


def _upgrade_user_login_time(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_users')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'last_login_time' not in columns:
        sync_conn.execute(text(
            f'ALTER TABLE app_users ADD COLUMN{guard} last_login_time BIGINT'
        ))


def _upgrade_package_payment_channels(sync_conn):
    from sqlalchemy import JSON, bindparam, inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('package_payment_channels')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'channels' not in columns:
        sync_conn.execute(text(f'ALTER TABLE package_payment_channels ADD COLUMN{guard} channels JSON'))
    update = text('''UPDATE package_payment_channels SET channels = :channels
                     WHERE channels IS NULL AND mode = :mode''').bindparams(bindparam('channels', type_=JSON))
    for mode, channels in {'google_play': ['google_play'], 'paypal': ['paypal'], 'both': ['google_play', 'paypal']}.items():
        sync_conn.execute(update, {'mode': mode, 'channels': channels})
    sync_conn.execute(text('UPDATE package_payment_channels SET channels = :channels WHERE channels IS NULL')
                      .bindparams(bindparam('channels', value=[], type_=JSON)))


def _upgrade_catalog_availability(sync_conn):
    """Keep existing products and gifts enabled by default."""
    from sqlalchemy import Text, inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    for table in ('app_products', 'app_gifts'):
        if not inspector.has_table(table):
            continue
        columns = {column['name']: column['type'] for column in inspector.get_columns(table)}
        if 'enabled' not in columns:
            sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} enabled BOOLEAN NOT NULL DEFAULT TRUE'))
        if table == 'app_products':
            for name in ('start_version', 'end_version'):
                if name not in columns:
                    sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN{guard} {name} VARCHAR(32) NOT NULL DEFAULT '0'"))
            if 'catalog_created_at' not in columns:
                sync_conn.execute(text(f'ALTER TABLE {table} ADD COLUMN{guard} catalog_created_at BIGINT'))

        elif (sync_conn.dialect.name == 'postgresql' and 'gift_name' in columns
              and not isinstance(columns['gift_name'], Text)):
            sync_conn.execute(text('ALTER TABLE app_gifts ALTER COLUMN gift_name TYPE TEXT'))


def _upgrade_order_product_snapshot(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('pay_orders')}
    if 'product_snapshot' not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE pay_orders ADD COLUMN{guard} product_snapshot JSON'))


def _upgrade_product_channel_rewards(sync_conn):
    from sqlalchemy import inspect, text

    columns = {column['name'] for column in inspect(sync_conn).get_columns('app_products')}
    if 'channel_rewards' not in columns:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE app_products ADD COLUMN{guard} channel_rewards JSON'))


def _upgrade_host_card_income(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    columns = {column['name'] for column in inspector.get_columns('host_settlement_config')}
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    if 'card_income_enabled' not in columns:
        sync_conn.execute(text(
            f'ALTER TABLE host_settlement_config ADD COLUMN{guard} '
            'card_income_enabled BOOLEAN NOT NULL DEFAULT FALSE'
        ))


def _upgrade_task_audience(sync_conn):
    from sqlalchemy import inspect, text

    if 'audience' not in {column['name'] for column in inspect(sync_conn).get_columns('app_tasks')}:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f"ALTER TABLE app_tasks ADD COLUMN{guard} audience VARCHAR(8) NOT NULL DEFAULT 'user'"))


def _upgrade_host_task_timezone(sync_conn):
    from sqlalchemy import inspect, text

    inspector = inspect(sync_conn)
    guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
    columns = {column['name'] for column in inspector.get_columns('app_users')}
    for name, definition in (('host_task_timezone', 'VARCHAR(64)'), ('host_task_timezone_set_at_ms', 'BIGINT')):
        if name not in columns:
            sync_conn.execute(text(f'ALTER TABLE app_users ADD COLUMN{guard} {name} {definition}'))


def _upgrade_call_connection_time(sync_conn):
    from sqlalchemy import inspect, text

    if 'connection_ms' not in {column['name'] for column in inspect(sync_conn).get_columns('call_audits')}:
        guard = ' IF NOT EXISTS' if sync_conn.dialect.name == 'postgresql' else ''
        sync_conn.execute(text(f'ALTER TABLE call_audits ADD COLUMN{guard} connection_ms INTEGER'))


async def init_db_tables():
    global _tables_initialized
    if _tables_initialized:
        return
    import models
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_upgrade_task_audience)
        await conn.run_sync(_upgrade_host_task_timezone)
        await conn.run_sync(_upgrade_package_payment_channels)
        await conn.run_sync(_upgrade_product_channel_rewards)
        await conn.run_sync(_upgrade_catalog_availability)
        await conn.run_sync(_upgrade_order_product_snapshot)
        await conn.run_sync(_upgrade_media_playback)
        await conn.run_sync(_upgrade_user_app_version)
        await conn.run_sync(_upgrade_user_login_time)
        await conn.run_sync(_upgrade_host_card_income)
        await conn.run_sync(_upgrade_call_connection_time)
    _tables_initialized = True

async def get_db():
    await init_db_tables()
    async with AsyncSessionLocal() as session:
        yield session
