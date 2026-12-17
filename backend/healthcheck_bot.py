"""Container healthcheck for the Telegram bot.

Exit 0 when the bot heartbeat is fresh, 1 otherwise. Replaces the old
`python -c "import sys; sys.exit(0)"` stub, which reported the bot as healthy
even when polling had died (e.g. revoked token, network outage, crash loop that
docker restart policy had not yet acted on).

Heartbeat is written by bot.heartbeat_loop every 60s.
"""
import sys
from datetime import datetime, timezone

from services.redis_client import cache_get

MAX_SILENCE_SECONDS = 300  # 5 minutes, same threshold as the worker check


def main() -> int:
    raw = cache_get("bot:heartbeat")
    if not raw:
        print("bot: no heartbeat recorded")
        return 1
    try:
        last = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        print(f"bot: unreadable heartbeat {raw!r}")
        return 1
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - last).total_seconds()
    if age > MAX_SILENCE_SECONDS:
        print(f"bot: heartbeat is {int(age)}s old (limit {MAX_SILENCE_SECONDS}s)")
        return 1
    print(f"bot: ok, heartbeat {int(age)}s ago")
    return 0


if __name__ == "__main__":
    sys.exit(main())
