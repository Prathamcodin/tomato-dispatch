"""Every Redis key and channel name in one place."""

# Rider locations: a GEO set of online riders, and when each online rider last pinged.
RIDERS_GEO = "riders:geo"
RIDERS_SEEN = "riders:seen"
# Riders of the test hook who are where they were created and have not pinged yet (test mode only).
RIDERS_AT_START = "riders:at_start"


def rider_location(rider_id: object) -> str:
    return f"rider:{rider_id}:loc"


def rider_orders(rider_id: object) -> str:
    """Orders a rider is currently carrying (used to fan out their pings)."""
    return f"rider:{rider_id}:orders"


def order_track(order_id: object) -> str:
    """Cached tracking state of an order, so location pings never touch Postgres."""
    return f"order:{order_id}:track"


# Dispatch queue (Redis Stream + consumer group) and delayed retries (sorted set by due time).
DISPATCH_STREAM = "dispatch:jobs"
DISPATCH_GROUP = "dispatchers"
DISPATCH_DELAYED = "dispatch:delayed"
DISPATCH_TIMINGS = "dispatch:timings"  # how long each stage of the last first offers took


def turn(task: str) -> str:
    """Held by whichever worker runs a periodic task this time."""
    return f"dispatch:turn:{task}"


# Realtime pub/sub channels. One pattern subscription per API process covers them all.
REALTIME_PATTERN = "rt:*"
OPS_CHANNEL = "rt:ops"


def order_channel(order_id: object) -> str:
    return f"rt:order:{order_id}"


def rider_channel(rider_id: object) -> str:
    return f"rt:rider:{rider_id}"


def rate_limit(bucket: str, subject: str) -> str:
    return f"rl:{bucket}:{subject}"
