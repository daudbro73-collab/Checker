"""Container healthcheck for the background worker.

Exit 0 when the worker heartbeat is fresh, 1 otherwise. Used by
docker-compose (aml-worker healthcheck) so a silently dead worker shows up as
`unhealthy` instead of looking fine.

Heartbeat is written by worker.py every treasury-loop tick and at start-up.
"""
import sys
from datetime import datetime, timezone

from services.redis_client import cache_get  # noqa: E402

MAX_SILENCE_SECONDS = 300  # 5 minutes


def main() -> int:
    raw = cache_get("worker:heartbeat")
    if not raw:
        print("worker: no heartbeat recorded")
        return 1
    try:
        last = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        print(f"worker: unreadable heartbeat {raw!r}")
        return 1
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - last).total_seconds()
    if age > MAX_SILENCE_SECONDS:
        print(f"worker: heartbeat is {int(age)}s old (limit {MAX_SILENCE_SECONDS}s)")
        return 1
    print(f"worker: ok, heartbeat {int(age)}s ago")
    return 0


if __name__ == "__main__":
    sys.exit(main())
