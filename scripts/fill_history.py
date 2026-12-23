"""Fill an EMPTY database with weeks of finished orders, to see whether the app stays fast when the city has a past.

    python scripts/fill_history.py --database-url postgresql://... --days 30 --per-day 50000

Per order: its offers (some ran out first), six to eight timeline events, a payment and an idempotency key, spread over the day
the way people eat. Everything is made inside PostgreSQL. It refuses a database that already has orders in it."""

import argparse
import asyncio
import time

import asyncpg

PEOPLE = """
INSERT INTO users (id, role, name, created_at)
  SELECT gen_random_uuid(), role, role || ' ' || n, now() - interval '90 days'
  FROM (VALUES ('customer', $1::int), ('restaurant', 2000), ('rider', 3000)) kinds (role, how_many), generate_series(1, how_many) n
"""
PLACES = """
INSERT INTO {table} (id, name, lat, lng{more})
  SELECT id, name, 12.97 + (random() - 0.5) * 0.25, 77.59 + (random() - 0.5) * 0.25{values} FROM users WHERE role = '{role}'
"""
DAY = [
    """CREATE TEMP TABLE c AS SELECT id, lat, lng, row_number() OVER () AS n FROM customers""",
    """CREATE TEMP TABLE r AS SELECT id, lat, lng, row_number() OVER () AS n FROM restaurants""",
    """CREATE TEMP TABLE d AS SELECT id, row_number() OVER () AS n FROM riders""",
    """CREATE UNIQUE INDEX ON c (n)""", """CREATE UNIQUE INDEX ON r (n)""", """CREATE UNIQUE INDEX ON d (n)""",
    """ANALYZE c""", """ANALYZE r""", """ANALYZE d""",
]  # fmt: skip
ORDERS = """
INSERT INTO orders (id, customer_id, restaurant_id, rider_id, status, payment_status, items, total, amount_paid, pickup_lat, pickup_lng,
    dropoff_lat, dropoff_lng, prep_minutes, version, created_at, updated_at, promised_at, paid_at, accepted_at, ready_at, assigned_at,
    picked_up_at, delivered_at, cancelled_at, dispatch_attempts, last_dispatch_at)
SELECT gen_random_uuid(), c.id, r.id, CASE WHEN ok THEN d.id END, CASE WHEN ok THEN 'DELIVERED' ELSE 'CANCELLED' END,
    CASE WHEN ok THEN 'PAID' ELSE 'PENDING' END, '[{"name": "Thali", "price": 180, "quantity": 1}, {"name": "Lassi", "price": 60, "quantity": 2}]',
    300, CASE WHEN ok THEN 300 ELSE 0 END, r.lat, r.lng, c.lat, c.lng, 15, 6, t, t + interval '38 minutes', t + ride,
    CASE WHEN ok THEN t + interval '30 seconds' END, CASE WHEN ok THEN t + interval '1 minute' END, CASE WHEN ok THEN t + interval '16 minutes' END,
    CASE WHEN ok THEN t + interval '17 minutes' END, CASE WHEN ok THEN t + interval '22 minutes' END, CASE WHEN ok THEN t + interval '38 minutes' END,
    CASE WHEN ok THEN NULL ELSE t + interval '31 minutes' END, 1, t + interval '16 minutes'
FROM (SELECT random() < 0.95 AS ok, 1 + floor(random() * $3)::int AS cn, 1 + floor(random() * 2000)::int AS rn, 1 + floor(random() * 3000)::int AS dn,
             make_interval(mins => 34 + floor(random() * 25)::int) AS ride,
             -- half of the orders come between 19:00 and 23:00 Indian time, the others spread over the day
             $1::timestamptz + CASE WHEN random() < 0.5 THEN interval '13.5 hours' + random() * interval '4 hours' ELSE random() * interval '23 hours' END AS t
      FROM generate_series(1, $2::int)) x JOIN c ON c.n = cn JOIN r ON r.n = rn JOIN d ON d.n = dn
"""
FOLLOWS = [
    """INSERT INTO offers (id, order_id, rider_id, status, created_at, expires_at, responded_at, distance_km, score, attempt)
       SELECT gen_random_uuid(), id, rider_id, 'ACCEPTED', assigned_at - interval '8 seconds', assigned_at + interval '22 seconds', assigned_at, 1.2, 1.2, 1
       FROM orders WHERE created_at >= $1 AND created_at < $2 AND status = 'DELIVERED'""",
    """INSERT INTO offers (id, order_id, rider_id, status, created_at, expires_at, responded_at, distance_km, score, attempt, close_reason)
       SELECT gen_random_uuid(), o.id, d.id, 'EXPIRED', ready_at, ready_at + interval '30 seconds', ready_at + interval '30 seconds', 1.0, 1.0, 1, 'timeout'
       FROM orders o JOIN d ON d.n = 1 + abs(hashtext(o.id::text)) % 3000 WHERE created_at >= $1 AND created_at < $2 AND status = 'DELIVERED' AND random() < 0.2""",
    """INSERT INTO order_events (order_id, type, from_status, to_status, actor_role, data, created_at)
       SELECT id, type, NULLIF(a, ''), NULLIF(b, ''), 'system', '{"note": "history"}', created_at + wait
       FROM orders, (VALUES ('status', '', 'PLACED', interval '0'), ('payment', '', '', interval '30 seconds'), ('status', 'PLACED', 'ACCEPTED', interval '1 minute'),
         ('status', 'ACCEPTED', 'READY', interval '16 minutes'), ('offer_created', '', '', interval '16 minutes'), ('offer_accepted', '', '', interval '17 minutes'),
         ('status', 'READY', 'PICKED_UP', interval '22 minutes'), ('status', 'PICKED_UP', 'DELIVERED', interval '38 minutes')) e (type, a, b, wait)
       WHERE created_at >= $1 AND created_at < $2 AND (status = 'DELIVERED' OR b = 'PLACED')""",
    """INSERT INTO payment_events (id, type, order_id, amount, signature, signed_at, outcome, received_at)
       SELECT 'evt_' || id, 'payment.succeeded', id, 300, repeat('a', 64), extract(epoch FROM paid_at)::bigint, 'paid', paid_at
       FROM orders WHERE created_at >= $1 AND created_at < $2 AND status = 'DELIVERED'""",
    """INSERT INTO idempotency_keys (user_id, key, request_hash, order_id, response_status, created_at)
       SELECT customer_id, id::text, repeat('b', 64), id, 201, created_at FROM orders
       WHERE created_at >= $1 AND created_at < $2 AND created_at > now() - interval '7 days'""",
]  # fmt: skip


async def main(url: str, days: int, per_day: int, customers: int) -> None:
    db = await asyncpg.connect(url.replace("+asyncpg", ""), command_timeout=1800)
    if await db.fetchval("SELECT count(*) FROM (SELECT 1 FROM orders LIMIT 1) x"):
        raise SystemExit("There are orders in this database already. This script is for an empty one.")
    started = time.time()
    await db.execute("SET synchronous_commit = off")
    await db.execute(PEOPLE, customers)
    for table, role, more, values in (("customers", "customer", "", ""), ("restaurants", "restaurant", "", "")):
        await db.execute(PLACES.format(table=table, role=role, more=more, values=values))
    await db.execute("INSERT INTO riders (id, name, capacity, active_orders) SELECT id, name, 2, 0 FROM users WHERE role = 'rider'")
    for statement in DAY:
        await db.execute(statement)
    first = await db.fetchval("SELECT date_trunc('day', now()) - make_interval(days => $1)", days)
    for day in range(days):
        begins, ends = await db.fetchrow("SELECT $1::timestamptz + make_interval(days => $2), $1::timestamptz + make_interval(days => $2 + 1)", first, day)
        await db.execute(ORDERS, begins, per_day, customers)
        for statement in FOLLOWS:
            await db.execute(statement, begins, ends)
        print(f"day {day + 1} of {days}, {time.time() - started:.0f} s", flush=True)
    await db.execute("VACUUM ANALYZE")
    rows = {table: await db.fetchval(f"SELECT count(*) FROM {table}") for table in ("orders", "offers", "order_events", "payment_events")}
    print(rows, "size:", await db.fetchval("SELECT pg_size_pretty(pg_database_size(current_database()))"), f"{time.time() - started:.0f} s")
    await db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--database-url", required=True)
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--per-day", type=int, default=50_000)
    p.add_argument("--customers", type=int, default=200_000)
    args = p.parse_args()
    asyncio.run(main(args.database_url, args.days, args.per_day, args.customers))
