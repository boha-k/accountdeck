"""The relay carrier: HTTPS to the owner's Cloudflare Worker (SPEC §4.10, §4.11). P2 fills it.

`http.client.HTTPSConnection` with the default TLS context, no proxy and no redirects; `providers.http.gate(url)`
(a public wrapper P2 adds around `_gate`) first, so safe mode refuses every host but a registered loopback test
server (fake_relay.FakeRelay), which is the one place plain HTTP is used. Requests send
`User-Agent: AccountDeck/<version>`, `Authorization: Bearer <token, base64url without padding>` and
`X-AD2-Mac: <mac id | invite-<16 hex>>`; group creation sends the setup token instead. A fetch is
`GET /v1/g/{group}/inbox?after={n}&wait={s}` (wait clamped to 0..25), remembering the highest version it was given.
Neither the token, nor a note body, nor the relay host is ever logged.
"""
from __future__ import annotations

from .carrier import Carrier


class RelayCarrier(Carrier):
    kind = "relay"

    def __init__(self, url: str, group: str, mac: str, token: bytes, *, timeout: float = 30.0):
        self.url, self.group, self.mac, self.timeout = url, group, mac, timeout
        self._token = token

    def put(self, recipient, slot, note):
        raise NotImplementedError("RelayCarrier.put: P2")

    def fetch(self, wait):
        raise NotImplementedError("RelayCarrier.fetch: P2")

    def health(self):
        raise NotImplementedError("RelayCarrier.health: P2")

    def close(self):
        raise NotImplementedError("RelayCarrier.close: P2")

    def create_group(self, setup_token):
        raise NotImplementedError("RelayCarrier.create_group: P2")

    def add_member(self, mac, token_sha256, *, invite, ttl):
        raise NotImplementedError("RelayCarrier.add_member: P2")

    def remove_member(self, mac):
        raise NotImplementedError("RelayCarrier.remove_member: P2")

    def delete_group(self):
        raise NotImplementedError("RelayCarrier.delete_group: P2")
