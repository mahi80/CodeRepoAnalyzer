import sys

from .db import get_db
from .repo import OrderRepository
from .reports import monthly_report


def main(argv=None) -> int:
    repo = OrderRepository(get_db())
    print(monthly_report(repo, int((argv or sys.argv)[1])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
