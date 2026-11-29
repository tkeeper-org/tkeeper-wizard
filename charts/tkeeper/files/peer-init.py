"""Prepares a keeper peer before start.

1. Creates the peer identity (EC P-384 key, self-signed certificate) on the peer volume once.
   The key never leaves the volume. Certificate renewal and SAN changes keep the key, so the
   SPKI pin stays valid.
2. Publishes the certificate and its SPKI pin to the peer's identity ConfigMap.
3. Waits for every other peer's certificate, checks the expected pins and writes the trust store
   and runtime.conf with keeper.peers bindings and TLS paths.

Runs on python3.9 with keytool from the keeper image.
"""

import datetime
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import configmap_path, fail, kube_request, log, not_after, spki_sha256  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-init"

KEYTOOL = "/opt/tkeeper-java/bin/keytool"
STATE = os.environ.get("STATE_DIR", "/var/lib/tkeeper")
RUNTIME = os.environ.get("RUNTIME_DIR", "/run/tkeeper")
REMOTE = os.environ.get("REMOTE_CERT_DIR", "/etc/tkeeper/remote")
TLS = os.path.join(STATE, "tls")
IDENTITY = os.path.join(TLS, "identity.p12")
IDENTITY_PASS = os.path.join(TLS, "identity.pass")
IDENTITY_SANS = os.path.join(TLS, "identity.sans")
IDENTITY_CERT = os.path.join(TLS, "identity.crt")
TRUST = os.path.join(RUNTIME, "peers-trust.p12")
JVM_TRUST = os.path.join(RUNTIME, "jvm-trust.p12")
# Trust stores hold public certificates only.
TRUST_PASS = "tkeeper-public-trust"
ALIAS = "peer"
VALIDITY_DAYS = 3650
RENEW_BEFORE = datetime.timedelta(days=90)
POLL_SECONDS = 5
LOG_EVERY_SECONDS = 60


def keytool(*arguments):
    result = subprocess.run([KEYTOOL, *arguments], capture_output=True, text=True)
    if result.returncode != 0:
        fail("keytool %s failed: %s" % (arguments[0], (result.stderr or result.stdout).strip()))
    return result.stdout


def write_private(path, content):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(content)


# --- identity


def identity_extensions(sans):
    return ["-ext", "SAN=" + ",".join("dns:" + name for name in sans),
            "-ext", "EKU=serverAuth,clientAuth",
            "-ext", "KU=digitalSignature"]


def export_certificate(password):
    return keytool("-exportcert", "-rfc", "-alias", ALIAS, "-keystore", IDENTITY,
                   "-storetype", "PKCS12", "-storepass", password)


def ensure_identity(fullname, sans):
    os.makedirs(TLS, mode=0o700, exist_ok=True)
    if not os.path.exists(IDENTITY):
        password = secrets.token_urlsafe(32)
        write_private(IDENTITY_PASS, password)
        keytool("-genkeypair", "-alias", ALIAS, "-keyalg", "EC", "-groupname", "secp384r1",
                "-sigalg", "SHA384withECDSA", "-dname", "CN=" + fullname,
                "-validity", str(VALIDITY_DAYS), "-keystore", IDENTITY, "-storetype", "PKCS12",
                "-storepass", password, *identity_extensions(sans))
        write_private(IDENTITY_SANS, ",".join(sans))
        log("created peer identity")

    with open(IDENTITY_PASS) as file:
        password = file.read().strip()
    pem = export_certificate(password)

    recorded = open(IDENTITY_SANS).read().strip() if os.path.exists(IDENTITY_SANS) else ""
    expiring = not_after(pem) - datetime.datetime.now(datetime.timezone.utc) < RENEW_BEFORE
    if recorded != ",".join(sans) or expiring:
        pin = spki_sha256(pem)
        keytool("-selfcert", "-alias", ALIAS, "-sigalg", "SHA384withECDSA", "-dname", "CN=" + fullname,
                "-validity", str(VALIDITY_DAYS), "-keystore", IDENTITY, "-storetype", "PKCS12",
                "-storepass", password, *identity_extensions(sans))
        write_private(IDENTITY_SANS, ",".join(sans))
        pem = export_certificate(password)
        if spki_sha256(pem) != pin:
            fail("certificate renewal changed the peer key")
        log("renewed peer certificate with the same key")

    os.chmod(IDENTITY, 0o600)
    write_private(IDENTITY_CERT, pem)
    return password, pem


def publish(namespace, fullname, pem, pin):
    status, _ = kube_request("PATCH", configmap_path(namespace, fullname + "-identity"),
                             {"data": {"tls.crt": pem, "spki-sha256": pin}})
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
    path = os.path.join(REMOTE, "%d.crt" % peer["id"])
    if not os.path.exists(path):
        return None
    content = open(path).read()
    return content if content.strip() else None


def collect_certificates(peers):
    pending = {peer["id"]: peer for peer in peers}
    certificates = {}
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
            certificates[peer_id] = (pem, pin)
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
    return certificates


# --- runtime files


def import_certificate(store, alias, pem):
    with tempfile.NamedTemporaryFile("w", suffix=".crt", dir=RUNTIME, delete=False) as file:
        file.write(pem)
    try:
        keytool("-importcert", "-noprompt", "-alias", alias, "-file", file.name,
                "-keystore", store, "-storetype", "PKCS12", "-storepass", TRUST_PASS)
    finally:
        os.unlink(file.name)


def build_peer_trust(certificates):
    for peer_id, (pem, _) in sorted(certificates.items()):
        import_certificate(TRUST, "peer-%d" % peer_id, pem)


def build_jvm_trust(bundle_path):
    keytool("-importkeystore", "-noprompt", "-srckeystore", "/etc/pki/java/cacerts",
            "-srcstorepass", "changeit", "-destkeystore", JVM_TRUST, "-deststoretype", "PKCS12",
            "-deststorepass", TRUST_PASS)
    content = open(bundle_path).read()
    blocks = content.split("-----END CERTIFICATE-----")
    count = 0
    for block in blocks:
        if "-----BEGIN CERTIFICATE-----" not in block:
            continue
        pem = block[block.index("-----BEGIN CERTIFICATE-----"):] + "-----END CERTIFICATE-----\n"
        import_certificate(JVM_TRUST, "extra-ca-%d" % count, pem)
        count += 1
    if count == 0:
        fail("auth.jwt.caBundle contains no PEM certificate")
    log("JVM trust store: system CAs and %d extra CA certificates" % count)


def runtime_config(password, others, certificates, public_mode):
    identity = {"key-store-path": IDENTITY, "key-store-password": password, "key-store-type": "PKCS12"}
    if public_mode == "secret":
        public_tls = {"enabled": True,
                      "certificate-chain-path": "/etc/tkeeper/public-tls/tls.crt",
                      "private-key-path": "/etc/tkeeper/public-tls/tls.key",
                      "refresh-every": os.environ.get("PUBLIC_TLS_REFRESH", "1m")}
    else:
        public_tls = dict(identity, enabled=True)
    keeper = {"server": {"public": {"tls": public_tls}}}
    if others:
        trust = {"trust-store-path": TRUST, "trust-store-password": TRUST_PASS, "trust-store-type": "PKCS12"}
        keeper["server"]["internal"] = {"tls": dict(identity, enabled=True, **{"client-auth": True}, **trust)}
        keeper["client"] = dict(identity, tls=True, **trust)
        keeper["peers"] = [{"id": peer["id"], "internal-url": peer["internalUrl"],
                            "tls-spki-sha256": certificates[peer["id"]][1]}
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

    password, pem = ensure_identity(fullname, sans)
    pin = spki_sha256(pem)
    if expected_pin and expected_pin != pin:
        fail("this peer's key has SPKI pin %s, but cluster.peers[%d].spkiSha256 expects %s. "
             "The peer volume holds a different identity than the one recorded for the cluster"
             % (pin, peer_id - 1, expected_pin))
    publish(namespace, fullname, pem, pin)
    log("peer %d identity published, SPKI pin %s" % (peer_id, pin))

    os.makedirs(RUNTIME, mode=0o700, exist_ok=True)
    for stale in (TRUST, JVM_TRUST):
        if os.path.exists(stale):
            os.unlink(stale)

    others = [peer for peer in peers if peer["id"] != peer_id]
    certificates = collect_certificates(others)
    if others:
        build_peer_trust(certificates)

    bundle = os.environ.get("JWKS_CA_FILE", "")
    if bundle and os.path.exists(bundle):
        build_jvm_trust(bundle)

    write_private(os.path.join(RUNTIME, "runtime.conf"),
                  runtime_config(password, others, certificates, public_mode))
    log("runtime configuration written for %d peers" % len(others))


if __name__ == "__main__":
    main()
