from dataclasses import dataclass, field

from pydantic import BaseModel


@dataclass
class OrderLine:
    sku: str
    qty: int
    unit_price: float


@dataclass
class Order:
    id: int
    customer_id: int
    lines: list[OrderLine] = field(default_factory=list)
    status: str = "new"


class OrderIn(BaseModel):
    customer_id: int
    skus: list[str]
