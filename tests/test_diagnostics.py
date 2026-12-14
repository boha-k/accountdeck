"""What linked Macs keep secret between them never reaches the log, however a caller hands it over (SPEC §4.9)."""
import json
import unittest

from tests.helpers import SyntheticTestCase
from tests.test_link_crypto import INVITE_TEXT

from accountdeck import diagnostics

SECRETS = ("invite", "invite_token", "relay_token", "setup_token", "pairing_code", "sealed", "private", "x25519",
           "ed25519")


class LinkSecretTests(SyntheticTestCase):
    def setUp(self):
        super().setUp()
        diagnostics.setup(self.paths)
        self.addCleanup(diagnostics.close)

    def logged(self, *args, **fields):
        diagnostics.log(*args, **fields)
        return json.loads(diagnostics.tail(1)[0])

    def test_an_invite_is_masked_in_any_text(self):
        for invite in (INVITE_TEXT, INVITE_TEXT.lower()):           # either way it lets a Mac in
            with self.subTest(invite[:9]):
                line = self.logged(f"link.test {invite}", said=f"Not read: {invite}.", lines=[invite, {"at": invite}])
                self.assertEqual((line["ev"], line["said"], line["lines"]),
                                 ("link.test <invite>", "Not read: <invite>.", ["<invite>", {"at": "<invite>"}]))

    def test_so_are_the_tokens_and_the_code_beside_their_names(self):
        line = self.logged("link.test", said='{"relay_token": "c3ludGhldGlj", "pairing_code": "7Q2M-X0ZK"}, '
                                             "setup_token=c3ludGhldGlj")
        self.assertEqual(line["said"], '{"relay_token": "<redacted>", "pairing_code": "<redacted>"}, '
                                       "setup_token=<redacted>")

    def test_every_secret_field_is_masked_in_the_log_and_in_a_manifest(self):
        secrets = dict.fromkeys(SECRETS, "c3ludGhldGlj")
        line = self.logged("link.test", **secrets, body={"action": "link-join", "parts": [secrets]})
        masked = dict.fromkeys(SECRETS, "<redacted>")
        self.assertEqual({name: line[name] for name in SECRETS}, masked)
        self.assertEqual(line["body"], {"action": "link-join", "parts": [masked]})
        manifest = diagnostics.Manifest.start("op_1", "link").set("join", secrets).set("join.text", INVITE_TEXT)
        self.assertNotIn(b"c3ludGhldGlj", manifest.save().read_bytes())
        self.assertEqual(manifest.load("op_1")["join"], {**masked, "text": "<invite>"})


if __name__ == "__main__":
    unittest.main()
