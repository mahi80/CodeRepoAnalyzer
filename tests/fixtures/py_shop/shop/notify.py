import requests

from .models import Order

RECEIPT_URL = "https://mail.example.com/send"


def send_receipt(order: Order, total: float) -> bool:
    payload = format_receipt(order, total)
    resp = requests.post(RECEIPT_URL, json=payload)
    return resp.ok


def format_receipt(order: Order, total: float) -> dict:
    return {"order": order.id, "total": total}
