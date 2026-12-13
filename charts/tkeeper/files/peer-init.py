"""Prepares a keeper peer before start.

1. Creates the peer identity (EC P-384 key, self-signed certificate, PEM) on the peer volume once.
   The key never leaves the volume. Certificate renewal and SAN changes keep the key, so the
   SPKI pin stays valid.
2. Publishes the certificate and its SPKI pin to the peer's identity ConfigMap.
3. Waits for every other peer's certificate, checks the expected pins and writes runtime.conf:
   TLS identities and keeper.peers with one pin per peer. The pins alone authenticate peers in
   both directions, so there are no trust stores.

Requires Python and OpenSSL.
"""

import datetime
import json
import os
import subprocess
import sys
from pathlib import Path
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import configmap_path, fail, kube_request, log, not_after, spki_sha256  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-init"

STATE = os.environ.get("STATE_DIR", "/var/lib/tkeeper")
RUNTIME = os.environ.get("RUNTIME_DIR", "/run/tkeeper")
REMOTE = os.environ.get("REMOTE_CERT_DIR", "/etc/tkeeper/remote")
TLS = os.path.join(STATE, "tls")
KEY = os.path.join(TLS, "tls.key")
CERT = os.path.join(TLS, "tls.crt")
SANS = os.path.join(TLS, "identity.sans")
LEGACY_STORE = os.path.join(TLS, "identity.p12")
LEGACY_PASS = os.path.join(TLS, "identity.pass")
VALIDITY_DAYS = 3650
RENEW_BEFORE = datetime.timedelta(days=90)
IDENTITY_REFRESH = "1h"
POLL_SECONDS = 5
LOG_EVERY_SECONDS = 60


def openssl(*arguments, data=None):
    result = subprocess.run(["openssl", *arguments], input=data, capture_output=True, text=True)
    if result.returncode != 0:
        fail("openssl %s failed: %s" % (arguments[0], (result.stderr or result.stdout).strip()))
    return result.stdout


def write_private(path, content):
    temporary = path + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(content)
    os.replace(temporary, path)


# --- identity


def self_sign(fullname, sans):
    """Writes a new certificate for the existing key."""
    temporary = CERT + ".tmp"
    openssl("req", "-x509", "-new", "-key", KEY, "-sha384", "-days", str(VALIDITY_DAYS),
            "-subj", "/CN=" + fullname,
            "-addext", "subjectAltName=" + ",".join("DNS:" + name for name in sans),
            "-addext", "extendedKeyUsage=serverAuth,clientAuth",
            "-addext", "keyUsage=critical,digitalSignature",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-out", temporary)
    os.chmod(temporary, 0o644)
    os.replace(temporary, CERT)
    write_private(SANS, ",".join(sans))


def migrate_legacy_store():
    """Moves a PKCS12 identity made by an earlier chart version to PEM files, keeping its key."""
    if os.path.exists(KEY) or not os.path.exists(LEGACY_STORE):
        return
    key = openssl("pkcs12", "-in", LEGACY_STORE, "-nocerts", "-nodes", "-passin", "file:" + LEGACY_PASS)
    key = openssl("pkey", data=key)
    write_private(KEY, key)
    os.unlink(LEGACY_STORE)
    os.unlink(LEGACY_PASS)
    log("moved the peer key from identity.p12 to PEM")


def ensure_identity(fullname, sans, expected_pin=""):
    os.makedirs(TLS, mode=0o700, exist_ok=True)
    migrate_legacy_store()
    if not os.path.exists(KEY):
        if expected_pin or os.path.exists(CERT) or os.path.exists(os.path.join(STATE, "db")):
            fail("peer identity key missing. Restore the original volume before starting Keeper")
        key = openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-384")
        write_private(KEY, key)
        self_sign(fullname, sans)
        log("created peer identity")
    elif not os.path.exists(CERT):
        self_sign(fullname, sans)

    pem = Path(CERT).read_text()
    if openssl("pkey", "-in", KEY, "-pubout") != openssl("x509", "-pubkey", "-noout", data=pem):
        fail("the certificate and private key on this volume do not match")
    if expected_pin and spki_sha256(pem) != expected_pin:
        fail("wrong peer volume. The identity does not match the recorded SPKI pin")
    recorded = Path(SANS).read_text().strip() if os.path.exists(SANS) else ""
    expiring = not_after(pem) - datetime.datetime.now(datetime.timezone.utc) < RENEW_BEFORE
    if recorded != ",".join(sans) or expiring:
        pin = spki_sha256(pem)
        self_sign(fullname, sans)
        pem = Path(CERT).read_text()
        if spki_sha256(pem) != pin:
            fail("certificate renewal changed the peer key")
        log("renewed peer certificate with the same key")
    return pem


def published_identity(namespace, fullname, expected):
    status, body = kube_request("GET", configmap_path(namespace, fullname + "-identity"))
    if status != 200:
        fail("cannot verify the existing identity for %s (HTTP %d)" % (fullname, status))
    data = body.get("data") or {}
    pin = data.get("spki-sha256")
    certificate = data.get("tls.crt")
    if (pin or certificate) and (not certificate or pin != spki_sha256(certificate)):
        fail("inconsistent published identity for " + fullname)
    if expected and pin and expected != pin:
        fail("the configured SPKI pin differs from the published identity of " + fullname)
    return expected or pin, body["metadata"]["resourceVersion"]


def publish(namespace, fullname, pem, pin, version):
    status, _ = kube_request("PATCH", configmap_path(namespace, fullname + "-identity"),
                             {"metadata": {"resourceVersion": version}, "data": {"tls.crt": pem, "spki-sha256": pin}})
    if status != 200:
        fail("cannot publish the peer certificate to ConfigMap %s/%s-identity (HTTP %d)"
             % (namespace, fullname, status))


def local_certificate(peer):
    status, body = kube_request("GET", configmap_path(peer["namespace"], peer["fullname"] + "-identity"))
    if status == 403:
        fail("access to ConfigMap %s/%s-identity is denied; check the chart RBAC"
             % (peer["namespace"], peer["fullname"]))
    if status != 200:
        return None
    return (body.get("data") or {}).get("tls.crt")


def remote_certificate(peer):
    path = Path(REMOTE) / ("%d.json" % peer["id"])
    if not path.exists():
        return None
    identity = json.loads(path.read_text())
    pin = identity.get("spkiSha256")
    pem = identity["certificate"]
    if not pin or spki_sha256(pem) != pin:
        fail("remote certificate and SPKI pin disagree for peer %d" % peer["id"])
    return pem


def collect_certificates(peers):
    pending = {peer["id"]: peer for peer in peers}
    pins = {}
    last_log = 0.0
    while pending:
        for peer_id, peer in list(pending.items()):
            pem = local_certificate(peer) if peer["local"] else remote_certificate(peer)
            if pem is None:
                continue
            try:
                pin = spki_sha256(pem)
            except ValueError as error:
                fail("certificate of peer %d is invalid: %s" % (peer_id, error))
            if peer["spkiSha256"] and peer["spkiSha256"] != pin:
                fail("certificate of peer %d has SPKI pin %s, expected %s"
                     % (peer_id, pin, peer["spkiSha256"]))
            pins[peer_id] = pin
            del pending[peer_id]
            log("peer %d certificate accepted, SPKI pin %s" % (peer_id, pin))
        if pending and time.monotonic() - last_log >= LOG_EVERY_SECONDS:
            last_log = time.monotonic()
            for peer_id, peer in sorted(pending.items()):
                where = ("ConfigMap %s/%s-identity" % (peer["namespace"], peer["fullname"])
                         if peer["local"] else "cluster.peers[%d].certificate" % (peer_id - 1))
                log("waiting for the certificate of peer %d in %s" % (peer_id, where))
        if pending:
            time.sleep(POLL_SECONDS)
    if len(set(pins.values())) != len(pins):
        fail("two peers present the same key; every peer needs its own identity")
    return pins


# --- runtime configuration


def runtime_config(others, pins, own_pin, public_mode):
    identity = {"certificate-chain-path": CERT, "private-key-path": KEY, "refresh-every": IDENTITY_REFRESH}
    if public_mode == "secret":
        public_tls = {"enabled": True,
                      "certificate-chain-path": "/etc/tkeeper/public-tls/tls.crt",
                      "private-key-path": "/etc/tkeeper/public-tls/tls.key",
                      "refresh-every": os.environ.get("PUBLIC_TLS_REFRESH", "1m")}
    else:
        public_tls = dict(identity, enabled=True)
    keeper = {"server": {"public": {"tls": public_tls}}}
    if others:
        if own_pin in pins.values():
            fail("another peer presents this peer's key; every peer needs its own identity")
        keeper["server"]["internal"] = {"tls": dict(identity, enabled=True, **{"client-auth": True})}
        keeper["client"] = dict(identity, tls=True)
        keeper["peers"] = [{"id": peer["id"], "internal-url": peer["internalUrl"],
                            "tls-spki-sha256": pins[peer["id"]], "can-initiate": peer["initiator"]}
                           for peer in sorted(others, key=lambda item: item["id"])]
    return json.dumps({"keeper": keeper}, indent=2)


def main():
    os.umask(0o077)
    peer_id = int(os.environ["PEER_ID"])
    namespace = os.environ["PEER_NAMESPACE"]
    fullname = os.environ["PEER_FULLNAME"]
    sans = [name for name in os.environ["PEER_SANS"].split(",") if name]
    peers = json.loads(os.environ["PEERS_JSON"])
    expected_pin = os.environ.get("PEER_SPKI_SHA256", "")
    public_mode = os.environ.get("PUBLIC_TLS_MODE", "self")

    pinned, version = published_identity(namespace, fullname, expected_pin)
    pem = ensure_identity(fullname, sans, pinned)
    pin = spki_sha256(pem)
    publish(namespace, fullname, pem, pin, version)
    log("peer %d identity published, SPKI pin %s" % (peer_id, pin))

    others = [peer for peer in peers if peer["id"] != peer_id]
    pins = collect_certificates(others)

    os.makedirs(RUNTIME, mode=0o700, exist_ok=True)
    write_private(os.path.join(RUNTIME, "runtime.conf"), runtime_config(others, pins, pin, public_mode))
    log("runtime configuration written for %d peers" % len(others))


if __name__ == "__main__":
    main()
