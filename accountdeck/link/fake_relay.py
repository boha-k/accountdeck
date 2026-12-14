"""A loopback HTTP server that implements the relay's API (SPEC §4.11) in plain Python, for tests. P2 fills it.

It must pass the same conformance items as `relay/worker.js` (tests/test_link_relay.py). It listens on 127.0.0.1 on a
free port (never 53157 or 53147), registers itself with `providers.http.register_test_host` (safe mode only), and
holds the setup token's SHA-256, never the token. `hub` carries the same fault controls as carrier.MemoryHub, applied
to its answers.
"""
from __future__ import annotations

import time


class FakeRelay:
    hub = None          # the MemoryHub whose faults apply; set by start()

    def __init__(self, *, setup_token: str, clock=time.time):
        self.clock = clock
        self._setup_token = setup_token

    def start(self) -> str:
        """Starts serving; returns its base URL (http://127.0.0.1:<port>), registered as a test host."""
        raise NotImplementedError("FakeRelay.start: P2")

    def stop(self) -> None:
        """Stops serving and unregisters the test host; returns once the server thread ended."""
        raise NotImplementedError("FakeRelay.stop: P2")
