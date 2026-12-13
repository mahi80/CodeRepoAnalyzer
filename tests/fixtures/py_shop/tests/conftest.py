import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from shop.api import router
from shop.db import Database
from shop.repo import OrderRepository
from shop.services import OrderService


@pytest.fixture
def service() -> OrderService:
    return OrderService(OrderRepository(Database(":memory:")))


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)
