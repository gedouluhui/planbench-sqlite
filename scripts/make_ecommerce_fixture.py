#!/usr/bin/env python3
"""Generate a deterministic e-commerce SQLite fixture without downloads."""
from __future__ import annotations

import argparse
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sqlite3

DEFAULT_ORDERS = 1_000_000
DEFAULT_CUSTOMERS = 10_000
STATUSES = ('paid', 'pending', 'shipped', 'cancelled')
REGIONS = ('north', 'south', 'east', 'west', 'central')
BASE_DATE = date(2024, 1, 1)


def generate(path: Path, orders: int, customers: int) -> dict:
    if orders < 1 or customers < 1:
        raise ValueError('orders and customers must be positive integers')
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb'):
        pass
    with sqlite3.connect(path) as con:
        con.execute('PRAGMA page_size=4096')
        con.execute('PRAGMA journal_mode=DELETE')
        con.execute('PRAGMA synchronous=OFF')
        con.execute('PRAGMA application_id=127837')
        con.executescript('''
            CREATE TABLE customers (
                customer_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                region TEXT NOT NULL
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                customer_id INTEGER NOT NULL REFERENCES customers(customer_id),
                total_cents INTEGER NOT NULL,
                status TEXT NOT NULL,
                ordered_on TEXT NOT NULL
            );
        ''')
        con.executemany(
            'INSERT INTO customers VALUES (?,?,?)',
            ((i, 'customer-' + str(i).zfill(6), REGIONS[(i - 1) % len(REGIONS)])
             for i in range(1, customers + 1)),
        )

        def rows():
            for i in range(1, orders + 1):
                yield (
                    i,
                    ((i - 1) * 37) % customers + 1,
                    500 + ((i - 1) * 19) % 200_000,
                    STATUSES[(i - 1) % len(STATUSES)],
                    (BASE_DATE + timedelta(days=((i - 1) * 13) % 730)).isoformat(),
                )

        con.executemany('INSERT INTO orders VALUES (?,?,?,?,?)', rows())
        con.commit()
        con.execute('VACUUM')
        integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
        if integrity != 'ok':
            raise RuntimeError('generated fixture failed integrity_check')
    return {
        'database': str(path),
        'customers': customers,
        'orders': orders,
        'total_rows': customers + orders,
        'bytes': path.stat().st_size,
        'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--orders', type=int, default=DEFAULT_ORDERS)
    parser.add_argument('--customers', type=int, default=DEFAULT_CUSTOMERS)
    args = parser.parse_args(argv)
    if args.orders < 1 or args.customers < 1:
        parser.error('--orders and --customers must be positive')
    if args.output.exists():
        parser.error('output already exists; choose a new path')
    try:
        summary = generate(args.output, args.orders, args.customers)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(2, 'fixture: ' + type(exc).__name__ + ': ' + str(exc) + '\n')
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
