# -*- coding: utf-8 -*-
"""测试用的 app 实例：不联网、不碰真实 uploads/notes。"""
import importlib
import os
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


@pytest.fixture()
def app_mod(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "test-password")
    monkeypatch.setenv("R2_ACCESS_KEY", "")
    monkeypatch.setenv("R2_SECRET_KEY", "")
    import hub_app

    importlib.reload(hub_app)

    # 用自己建的临时目录：不吃 pytest 的 tmp_path，避免沙箱/ACL 干扰
    base = tempfile.mkdtemp(prefix="cetacea-test-", dir=tempfile.gettempdir())
    monkeypatch.setattr(hub_app, "UPLOAD_DIR", os.path.join(base, "uploads"))
    monkeypatch.setattr(hub_app, "NOTE_DIR", os.path.join(base, "notes"))
    monkeypatch.setattr(hub_app, "PART_DIR", os.path.join(base, "parts"))
    for p in (hub_app.UPLOAD_DIR, hub_app.NOTE_DIR, hub_app.PART_DIR):
        os.makedirs(p, exist_ok=True)
    hub_app.app.config.update(TESTING=True)
    yield hub_app
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture()
def client(app_mod):
    c = app_mod.app.test_client()
    c.post("/login", data={"password": "test-password"})
    return c
