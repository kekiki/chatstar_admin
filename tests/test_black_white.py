import json
import os
import re
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


with patch.dict(os.environ, {
    "ENV_MODE": "test",
    "DATABASE_URL": "postgresql://test:test@localhost/test",
    "SECRET_KEY": "test-key",
    **{f"R2_{name}": "test" for name in (
        "ACCESS_KEY", "SECRET_KEY", "ACCOUNT_ID", "BUCKET_NAME", "ENDPOINT", "PUBLIC_DOMAIN"
    )},
}):
    from auth import create_access_token
    from models import BlackWhiteDevice, BlackWhiteIp, BlackWhiteUser
    from routers.black_white import get_db, router


class BlackWhiteRoutesTest(unittest.TestCase):
    update_url = "/admin/api/update_black_white"
    list_url = "/admin/black_white"
    entry_types = {
        "user": (BlackWhiteUser, {"user_id": 123}),
        "ip": (BlackWhiteIp, {"ip": "192.0.2.1"}),
        "device": (BlackWhiteDevice, {"device_id": "device-1"}),
    }
    original_remarks = '原备注：\'引号\'、<tag>、"双引号"\n第二行'

    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
        )
        self.addCleanup(self.engine.dispose)
        for model, _ in self.entry_types.values():
            model.__table__.create(self.engine)
        with Session(self.engine) as session:
            for model, fields in self.entry_types.values():
                session.add(model(id=1, status=1, remarks=self.original_remarks, **fields))
            session.commit()

        async def test_db():
            with Session(self.engine) as session:
                db = AsyncMock(spec=AsyncSession)
                for method in ("execute", "get", "delete", "commit"):
                    getattr(db, method).side_effect = getattr(session, method)
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = test_db
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.client.cookies.set("admin_token", create_access_token({"sub": "test-admin"}))

    def edit(self, kind, status, **fields):
        return self.client.put(self.update_url, json={"kind": kind, "id": 1, "status": status, **fields})

    def test_modal_exposes_four_statuses_and_prefills_existing_fields(self):
        for kind in self.entry_types:
            with self.subTest(kind=kind):
                response = self.client.get(self.list_url, params={"kind": kind})
                self.assertEqual(response.status_code, 200)
                self.assertIn('data-id="1" data-status="1"', response.text)
                remarks = re.search(r"data-remarks='([^']*)'", response.text).group(1)
                self.assertEqual(json.loads(remarks), self.original_remarks)
                modal = response.text.split('id="editBlackWhiteModal"', 1)[1]
                for value, label in (("normal", "正常"), (0, "审核"), (1, "黑名单"), (2, "白名单")):
                    self.assertIn(f'<option value="{value}">{label}</option>', modal)

    def test_updates_status_and_remarks_for_each_list_type(self):
        for kind, (model, fields) in self.entry_types.items():
            for status, remarks in ((0, "待确认"), (2, "通过"), (1, "")):
                with self.subTest(kind=kind, status=status):
                    response = self.edit(kind, status, remarks=remarks)
                    self.assertEqual(response.status_code, 200, response.text)
                    with Session(self.engine) as session:
                        item = session.get(model, 1)
                        self.assertEqual((item.status, item.remarks), (status, remarks))
                        for key, value in fields.items():
                            self.assertEqual(getattr(item, key), value)

    def test_normal_deletes_only_the_selected_kind_and_record(self):
        with Session(self.engine) as session:
            session.add(BlackWhiteUser(id=2, user_id=456, status=0, remarks="保留"))
            session.commit()

        for kind, (model, _) in self.entry_types.items():
            with self.subTest(kind=kind):
                response = self.edit(kind, "normal")
                self.assertEqual(response.status_code, 200, response.text)
                with Session(self.engine) as session:
                    self.assertIsNone(session.get(model, 1))
                    self.assertEqual(session.get(BlackWhiteUser, 2).remarks, "保留")
                response = self.client.get(self.list_url, params={"kind": kind})
                self.assertNotIn('data-id="1"', response.text)

    def test_invalid_or_unauthenticated_edits_do_not_change_the_entry(self):
        self.assertEqual(self.edit("user", 3).status_code, 422)
        self.assertEqual(self.edit("invalid", 1).status_code, 422)
        self.assertEqual(self.edit("user", 0, id=99).status_code, 404)
        self.client.cookies.clear()
        self.assertEqual(self.edit("user", "normal").status_code, 401)
        with Session(self.engine) as session:
            item = session.get(BlackWhiteUser, 1)
            self.assertEqual((item.status, item.remarks), (1, self.original_remarks))
