"""Delete abandoned registration challenges.

Run as ``python -m src.auth.cleanup`` from the project root, with the same
database environment the API uses (``DB_HOST``/``DB_USER``/... or the pooled
variables). It deletes only rows that expired more than 24 hours ago, in bounded
batches, and never touches ``users`` or any other table.

Scheduling: the API already sweeps opportunistically (at most once per process
per hour, on a real registration) so a low-traffic deployment still drains. For
a guaranteed schedule, point a Render Cron Job / uptime scheduler at this module.
"""

from __future__ import annotations

import logging

from .api import auth_service

logger = logging.getLogger("retailmind.auth.cleanup")


def main() -> int:
    logging.basicConfig(level=logging.INFO)
    try:
        removed = auth_service().purge_expired_registration_otp_challenges()
    except Exception:
        # No address, code or row content is ever logged: a count is all a
        # maintenance log needs, and a failure must not look like success.
        logger.warning("Expired registration challenge cleanup failed")
        return 1
    logger.info("Removed %s expired registration challenges", removed)
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
