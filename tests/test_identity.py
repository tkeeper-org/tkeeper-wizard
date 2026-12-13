import importlib.util
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "charts" / "tkeeper" / "files"


def script(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IdentityTest(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.root = Path(state.name)
        with patch.dict(os.environ, STATE_DIR=state.name):
            self.init = script("peer-init")
        self.output = StringIO()
        log = redirect_stdout(self.output)
        log.__enter__()
        self.addCleanup(log.__exit__, None, None, None)
        self.original = self.init.ensure_identity("peer", ["peer"])
        self.pin = self.init.spki_sha256(self.original)

    def test_renewal_preserves_the_original_pin(self):
        renewed = self.init.ensure_identity("peer", ["peer", "new.example"], self.pin)
        self.assertNotEqual(self.original, renewed)
        self.assertEqual(self.init.spki_sha256(renewed), self.pin)
        self.assertEqual(self.init.ensure_identity("peer", ["peer", "new.example"], self.pin), renewed)

    def test_replacement_volume_cannot_overwrite_a_published_identity(self):
        (self.root / "tls").rename(self.root / "detached")
        with patch.object(self.init, "kube_request", return_value=(200, {
                "metadata": {"resourceVersion": "23"}, "data": {"spki-sha256": self.pin, "tls.crt": self.original}
        })) as api, patch.dict(os.environ, PEER_ID="1", PEER_NAMESPACE="test", PEER_FULLNAME="peer",
                              PEER_SANS="peer", PEERS_JSON="[]"):
            mask = os.umask(0o077)
            self.addCleanup(os.umask, mask)
            with self.assertRaises(SystemExit):
                self.init.main()
            api.assert_called_once_with("GET", "/api/v1/namespaces/test/configmaps/peer-identity")
        self.assertFalse(Path(self.init.KEY).exists())

    def test_damaged_volume_does_not_get_a_new_key(self):
        Path(self.init.KEY).unlink()
        with self.assertRaises(SystemExit):
            self.init.ensure_identity("peer", ["peer"])
        self.assertFalse(Path(self.init.KEY).exists())

    def test_reject_swapped_keys_before_renewal(self):
        other = self.init.openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-384")
        Path(self.init.KEY).write_text(other)
        with self.assertRaises(SystemExit):
            self.init.ensure_identity("peer", ["new.example"])
        self.assertEqual(Path(self.init.CERT).read_text(), self.original)

    def test_federated_peers_reject_wrong_and_duplicate_certificates(self):
        peers = [{"id": i, "local": False, "spkiSha256": self.pin} for i in (2, 3)]
        with patch.object(self.init, "remote_certificate", return_value=self.original):
            with self.assertRaises(SystemExit):
                self.init.collect_certificates(peers)
            peers[0]["spkiSha256"] = "different"
            with self.assertRaises(SystemExit):
                self.init.collect_certificates(peers[:1])

    def test_hub_refuses_to_replace_a_trusted_key(self):
        hub = script("hub-peers")
        peer = {"id": 1, "namespace": "test", "fullname": "peer", "spkiSha256": ""}
        path = self.root / "1.crt"
        path.write_text(self.original)
        (self.root / "tls").rename(self.root / "detached")
        other = self.init.ensure_identity("peer", ["peer"])
        with patch.object(hub, "kube_request", return_value=(200, {"data": {"tls.crt": other}})):
            hub.sync(peer, self.root, {})
        self.assertEqual(path.read_text(), self.original)

    def test_waiting_peer_checks_the_pin_delivered_with_a_late_certificate(self):
        peer = {"id": 2, "local": False, "spkiSha256": ""}
        self.init.REMOTE = self.root
        self.assertIsNone(self.init.remote_certificate(peer))
        path = self.root / "2.json"
        identity = {"spkiSha256": "wrong", "certificate": self.original}
        path.write_text(json.dumps(identity))
        with self.assertRaises(SystemExit):
            self.init.collect_certificates([peer])
        identity["spkiSha256"] = self.pin
        path.write_text(json.dumps(identity))
        self.assertEqual(self.init.collect_certificates([peer]), {2: self.pin})
