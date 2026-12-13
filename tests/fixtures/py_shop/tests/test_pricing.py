from shop.models import Order, OrderLine
from shop.pricing import line_total, order_total


def test_line_total():
    assert line_total(OrderLine("a", 2, 5.0)) == 10.0


def test_order_total():
    order = Order(id=1, customer_id=1, lines=[OrderLine("a", 1, 10.0)])
    assert order_total(order) == 12.0
