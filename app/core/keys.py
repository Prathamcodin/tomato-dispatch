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


def usual_extra(fleet: str, north: int, east: int) -> str:
    """How the last deliveries from one neighbourhood went: app/tracking/usual.py."""
    return f"usual:{fleet}:{north}:{east}"


def order_track(order_id: object) -> str:
    """Cached tracking state of an order, so location pings never touch Postgres."""
    return f"order:{order_id}:track"


# The dispatch queue (Redis Stream + consumer group) and the lanes beside it, explained in app/dispatch/queue.py.
DISPATCH_STREAM = "dispatch:jobs"
DISPATCH_GROUP = "dispatchers"
DISPATCH_QUEUED = "dispatch:queued"  # which orders have a job waiting on the queue, and since when
DISPATCH_WORKING = "dispatch:working"  # which orders a worker is looking at right now, and since when
DISPATCH_RIDERS = "dispatch:riders"  # riders who can take another order, and since when
DISPATCH_DELAYED = "dispatch:delayed"  # orders nobody could take, and when to look again: the slow lane
DISPATCH_TIMINGS = "dispatch:timings"  # how long each stage of the last first offers took


def dispatch_counts(day: object) -> str:
    """How many searches there were on this day, and what came of them."""
    return f"dispatch:counts:{day}"


def turn(task: str) -> str:
    """Held by whichever worker runs a periodic task this time."""
    return f"dispatch:turn:{task}"


HTTP_COUNTS = "metrics:http"  # requests by route and status, and how long they took (app/core/metrics.py)

# Realtime pub/sub channels. One pattern subscription per API process covers them all.
REALTIME_PATTERN = "rt:*"


def close_channel(stream_id: str) -> str:
    """Tells whichever API process holds this stream to close it (the limit on streams is for all processes together)."""
    return f"rt:close:{stream_id}"


def streams(person: object, channel: str | None = None) -> str:
    """The open streams of one person, oldest first: all of them, or those on one channel."""
    return f"streams:{person}" + (f":{channel}" if channel else "")


def streams_alive(person: object) -> str:
    """When each of a person's streams last said it is still open."""
    return f"streams:{person}:alive"


def order_channel(order_id: object) -> str:
    return f"rt:order:{order_id}"


def rider_channel(rider_id: object) -> str:
    return f"rt:rider:{rider_id}"


def rate_limit(bucket: str, subject: str) -> str:
    return f"rl:{bucket}:{subject}"
