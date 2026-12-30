"""Event-loop selection tests."""

from __future__ import annotations

import asyncio
import sys

from ratelimit.loop import selector_loop_factory


def test_selector_loop_factory_avoids_proactor_on_windows() -> None:
    loop = selector_loop_factory()
    try:
        if sys.platform == "win32":
            assert isinstance(loop, asyncio.SelectorEventLoop)
        else:
            assert not loop.is_closed()
    finally:
        loop.close()
