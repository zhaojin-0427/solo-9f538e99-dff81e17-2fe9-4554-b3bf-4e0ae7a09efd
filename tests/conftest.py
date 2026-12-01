"""pytest 全局夹具：每个测试使用独立的临时 SQLite 库。"""

import os
import tempfile

import pytest

from app import db, services


@pytest.fixture()
def temp_db(monkeypatch):
    tmpdir = tempfile.mkdtemp()
    path = os.path.join(tmpdir, "test_exam.db")
    monkeypatch.setenv("EXAM_DB_PATH", path)
    db.init_db(path)
    # 每个测试用全新的会话注册表，避免会话互相干扰
    services.registry = services.SessionRegistry()
    yield path
