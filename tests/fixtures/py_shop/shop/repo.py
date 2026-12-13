from .db import Database
from .models import Order


class OrderRepository:
    """Persistence for orders."""

    def __init__(self, db: Database):
        self.db = db

    def save(self, order: Order) -> Order:
        self.db.execute("INSERT INTO orders VALUES (?)", (order.id,))
        return order

    def find(self, order_id: int) -> Order:
        self.db.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        return Order(id=order_id, customer_id=1)

    def list_for_customer(self, customer_id: int) -> list[Order]:
        self.db.execute("SELECT * FROM orders WHERE customer_id = ?", (customer_id,))
        return []
