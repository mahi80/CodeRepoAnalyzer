from .pricing import legacy_round, order_total
from .repo import OrderRepository


def monthly_report(repo: OrderRepository, customer_id: int) -> float:
    orders = repo.list_for_customer(customer_id)
    total = 0.0
    for o in orders:
        total += order_total(o)
    return legacy_round(total)
