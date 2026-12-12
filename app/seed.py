"""(Re)build ``data/retail_orders.db`` from the synthetic seed file.

Usage:  python -m app.seed
"""

from __future__ import annotations

from app.config import get_settings
from app.db import RetailDB


def main() -> None:
    s = get_settings()
    db = RetailDB(s.db_path)
    db.seed(s.seed_path)
    print(f"Seeded {len(db.list_users())} synthetic users and their orders into {s.db_path}")
    db.close()


if __name__ == "__main__":
    main()
