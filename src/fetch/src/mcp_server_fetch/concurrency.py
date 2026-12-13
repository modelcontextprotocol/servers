# How many fetched pages the server simplifies at once (#5866, the follow-up
# to GHSA-3xw7-4r9f-3qf8): the default, the bounds, and how a configured value
# is read.
#
# Simplifying a page is the expensive part of a fetch: a Readability.js
# process and a Python worker, each allowed up to MEMORY_LIMIT_BYTES and the
# page's whole deadline. Without a cap, concurrent requests multiply that
# cost. So at most this many pages are simplified at once; a page beyond it
# waits for a slot, and the wait counts against the page's deadline
# (`simplify.DEADLINE_SECONDS`), so a page that gets no slot in time fails
# with a tool error saying the server is busy. Fetches that simplify nothing
# (raw, Markdown, JSON, plain text) take no slot. A cancelled fetch gives its
# slot back once its thread has ended (#5838): when its process has been
# killed, or the one-time Node.js probe it was running is done.
#
# It is configured as the timeout is (`timeout.py`): the
# `FETCH_MAX_CONCURRENT_EXTRACTIONS` environment variable, which
# `--max-concurrent-extractions` overrides by being copied into it in
# `main()`, read once by `create_server`. A bad value stops the server at
# startup rather than failing every request.

import argparse
import os

DEFAULT_MAX_CONCURRENT_EXTRACTIONS = 4
MIN_MAX_CONCURRENT_EXTRACTIONS = 1
MAX_MAX_CONCURRENT_EXTRACTIONS = 64
MAX_CONCURRENT_EXTRACTIONS_ENV = "FETCH_MAX_CONCURRENT_EXTRACTIONS"


def parse_max_concurrent_extractions(value: str) -> int:
    """Parse the cap, as the ``--max-concurrent-extractions`` argparse type.

    Raises ``argparse.ArgumentTypeError``, whose message argparse prints as is.
    """
    try:
        cap = int(value.strip())
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number")
    if not MIN_MAX_CONCURRENT_EXTRACTIONS <= cap <= MAX_MAX_CONCURRENT_EXTRACTIONS:
        raise argparse.ArgumentTypeError(
            f"{cap} is outside {MIN_MAX_CONCURRENT_EXTRACTIONS}.."
            f"{MAX_MAX_CONCURRENT_EXTRACTIONS}"
        )
    return cap


def max_concurrent_extractions_from_env() -> int:
    """The cap: ``FETCH_MAX_CONCURRENT_EXTRACTIONS`` when set, else 4.

    Raises ``ValueError`` for an unparseable or out-of-range value.
    """
    value = os.environ.get(MAX_CONCURRENT_EXTRACTIONS_ENV, "").strip()
    if not value:
        return DEFAULT_MAX_CONCURRENT_EXTRACTIONS
    try:
        return parse_max_concurrent_extractions(value)
    except argparse.ArgumentTypeError as e:
        raise ValueError(f"{MAX_CONCURRENT_EXTRACTIONS_ENV}: {e}") from None
