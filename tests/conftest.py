"""pytest 全局夹具：每个测试使用独立的临时 SQLite 库。"""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

from app import db, main, services


@pytest.fixture()
def temp_db(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "test_exam.db")
    monkeypatch.setenv("EXAM_DB_PATH", path)
    db.init_db(path)
    # 每个测试用全新的会话注册表，避免会话互相干扰
    services.registry = services.SessionRegistry()
    yield path


@pytest.fixture()
def client(temp_db):
    """对应用的 TestClient（进入上下文时触发 lifespan 建表/迁移）。"""
    with TestClient(main.app) as c:
        yield c
