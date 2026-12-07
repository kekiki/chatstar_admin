"""Create an administrator or interactively rotate an existing password."""
import argparse
import asyncio
from getpass import getpass

from sqlalchemy import select

import auth
from database import AsyncSessionLocal, engine, init_db_tables
from models import AdminUser


async def save_password(username: str, password: str, rotate: bool):
    if not rotate:
        await init_db_tables()
    async with AsyncSessionLocal() as session:
        admin = await session.scalar(select(AdminUser).where(AdminUser.username == username))
        if rotate and admin is None:
            raise SystemExit('管理员不存在，未修改任何密码。')
        if not rotate and admin is not None:
            raise SystemExit('管理员已存在。如需修改密码，请使用 --rotate-password。')
        password_hash = auth.get_password_hash(password)
        if admin is None:
            session.add(AdminUser(username=username, password=password_hash))
        else:
            admin.password = password_hash
        await session.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--username', default='admin')
    parser.add_argument('--rotate-password', action='store_true')
    args = parser.parse_args()
    password = getpass('请输入新的后台密码（不会显示）：')
    if not 16 <= len(password) or len(password.encode('utf-8')) > 72:
        raise SystemExit('请输入至少 16 个字符、且 UTF-8 编码不超过 72 字节的密码。')
    if password != getpass('请再次输入新密码：'):
        raise SystemExit('两次输入不一致，密码未修改。')

    async def run():
        try:
            await save_password(args.username, password, args.rotate_password)
        finally:
            await engine.dispose()

    asyncio.run(run())
    print('管理员密码已更新。' if args.rotate_password else '管理员已创建。')


if __name__ == '__main__':
    main()
