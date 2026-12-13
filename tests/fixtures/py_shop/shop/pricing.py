from .models import Order, OrderLine

TAX_RATE = 0.2


def line_total(line: OrderLine) -> float:
    return line.qty * line.unit_price


def order_total(order: Order) -> float:
    subtotal = sum(line_total(ln) for ln in order.lines)
    return apply_tax(subtotal)


def apply_tax(amount: float) -> float:
    return amount * (1 + TAX_RATE)


def legacy_round(amount: float) -> float:
    return round(amount, 2)
