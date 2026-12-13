"""Gives Hub the certificates of the peers this release installs.

Each peer publishes its certificate to its identity ConfigMap. This loop copies it to the file the
Hub cluster manifest names in certificateFile; Hub rereads the file and pins the peer's key.

A certificate whose key differs from cluster.peers[].spkiSha256 is refused. A key that differs
from the one already written is not copied either: Hub keeps refusing the peer and shows both
fingerprints until someone records the new key in cluster.peers[].spkiSha256.

Input: PEERS_JSON, CERT_DIR.
"""

import json
import os
import sys
from pathlib import Path
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import configmap_path, kube_request, log, spki_sha256  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-hub-peers"

POLL_SECONDS = 15


def current_pin(path):
    if not os.path.exists(path):
        return None
    try:
        return spki_sha256(Path(path).read_text())
    except ValueError:
        return None


def write(path, pem):
    temporary = path + ".tmp"
    with open(temporary, "w") as file:
        file.write(pem)
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def sync(peer, directory, reported):
    status, body = kube_request("GET", configmap_path(peer["namespace"], peer["fullname"] + "-identity"))
    if status != 200:
        if reported.get(peer["id"]) != status:
            log("peer %d: cannot read its identity ConfigMap (HTTP %d)" % (peer["id"], status))
            reported[peer["id"]] = status
        return
    pem = (body.get("data") or {}).get("tls.crt")
    if not pem:
        return
    try:
        pin = spki_sha256(pem)
    except ValueError as error:
        log("peer %d: published certificate is invalid: %s" % (peer["id"], error))
        return
    if peer["spkiSha256"] and pin != peer["spkiSha256"]:
        if reported.get(peer["id"]) != pin:
            log("peer %d: published key %s differs from cluster.peers[%d].spkiSha256 %s; not passed to Hub"
                % (peer["id"], pin, peer["id"] - 1, peer["spkiSha256"]))
            reported[peer["id"]] = pin
        return
    path = os.path.join(directory, "%d.crt" % peer["id"])
    known = current_pin(path)
    if known and known != pin and pin != peer["spkiSha256"]:
        if reported.get(peer["id"]) != pin:
            log("peer %d: published key %s replaces %s; not passed to Hub. Record the new key in "
                "cluster.peers[%d].spkiSha256 if the peer was rebuilt on purpose"
                % (peer["id"], pin, known, peer["id"] - 1))
            reported[peer["id"]] = pin
        return
    if not os.path.exists(path) or Path(path).read_text() != pem:
        write(path, pem)
        log("peer %d: certificate passed to Hub, SPKI pin %s" % (peer["id"], pin))
    reported.pop(peer["id"], None)


def main():
    peers = json.loads(os.environ["PEERS_JSON"])
    directory = os.environ.get("CERT_DIR", "/run/hub/peers")
    reported = {}
    while True:
        for peer in peers:
            sync(peer, directory, reported)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
