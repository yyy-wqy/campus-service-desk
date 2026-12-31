from functools import wraps
import random
import time

from django.db import OperationalError, connection


def retry_sqlite_lock(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        for attempt in range(100):
            try:
                return view(*args, **kwargs)
            except OperationalError as error:
                if connection.vendor != "sqlite" or "locked" not in str(error).lower() or attempt == 99:
                    raise
                # Stagger retries so competing read transactions can finish upgrading to writes.
                time.sleep(random.uniform(0.025, 0.075))
    return wrapped
