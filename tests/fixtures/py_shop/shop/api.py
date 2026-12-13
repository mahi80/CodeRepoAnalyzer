from fastapi import APIRouter, Depends

from .db import get_db
from .models import Order, OrderIn
from .repo import OrderRepository
from .services import OrderService

router = APIRouter(prefix="/orders")


def get_service(db=Depends(get_db)) -> OrderService:
    return OrderService(OrderRepository(db))


@router.post("")
def create_order(body: OrderIn, svc: OrderService = Depends(get_service)) -> Order:
    return svc.place_order(body.customer_id, body.skus)


@router.get("/{order_id}")
def read_order(order_id: int, svc: OrderService = Depends(get_service)) -> Order:
    return svc.repo.find(order_id)


@router.delete("/{order_id}")
def cancel(order_id: int, svc: OrderService = Depends(get_service)) -> Order:
    return svc.cancel_order(order_id)
