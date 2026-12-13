from . import notify
from .models import Order, OrderLine
from .pricing import order_total
from .repo import OrderRepository


class OrderService:
    def __init__(self, repo: OrderRepository):
        self.repo = repo

    def place_order(self, customer_id: int, skus: list[str]) -> Order:
        """Create, price, store and confirm an order."""
        order = Order(id=1, customer_id=customer_id, lines=[OrderLine(s, 1, 10.0) for s in skus])
        total = order_total(order)
        saved = self.repo.save(order)
        notify.send_receipt(saved, total)
        return saved

    def cancel_order(self, order_id: int) -> Order:
        order = self.repo.find(order_id)
        order.status = "cancelled"
        return self.repo.save(order)


class AuditedOrderService(OrderService):
    def place_order(self, customer_id: int, skus: list[str]) -> Order:
        order = super().place_order(customer_id, skus)
        audit(order)
        return order


def audit(order: Order) -> None:
    print("audit", order.id)
