"""FastAPI 应用导入和生命周期烟测。"""
import importlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_app_imports():
    """生产应用模块应能正常导入。"""
    module = importlib.import_module("api.main")
    assert module.app is not None


def test_fastapi_lifespan_starts_and_stops():
    """验证 FastAPI 生命周期可以启动和关闭，且不访问真实外部服务。"""
    state = []

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state.append("started")
        yield
        state.append("stopped")

    app = FastAPI(lifespan=lifespan)
    app.get("/health")(lambda: {"status": "ok"})

    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert state == ["started"]

    assert state == ["started", "stopped"]
