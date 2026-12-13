"""Creates the secrets and internal TLS identities of a TKeeper install, once.

Helm templates cannot make secrets safely: random values change on every render, so GitOps tools
would rotate them. This Job creates each Secret only when it is missing and never rotates it.

- Random secrets (boot token, registry read credentials, database passwords, Keycloak first admin)
  get the same value in every namespace that needs them.
- Internal identities (Hub, Keycloak, Postgres) are self-signed EC P-384 certificates with
  CA:FALSE. There is no CA key: clients trust each certificate directly, and Java refuses
  certificates signed by a trusted key that is not a CA. A certificate is renewed with the same key
  when its names change or it expires within 90 days. Java also refuses the renewed certificate
  against the old copy, so the trust ConfigMaps get both copies first and the Secret changes only
  after RENEW_GRACE_SECONDS, when keepers have reread their trust.
- Trust ConfigMaps carry the internal certificates to the namespaces whose pods connect to them.

Requires Python and OpenSSL. Input: SETUP_JSON.
"""

import base64
import datetime
import json
import os
import secrets
import string
import subprocess
import sys
from pathlib import Path
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import fail, kube_request, log, not_after, pem_certificates, spki_sha256  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-setup"

ALPHABET = string.ascii_letters + string.digits
VALIDITY_DAYS = 3650
RENEW_BEFORE = datetime.timedelta(days=90)
SANS_ANNOTATION = "tkeeper.org/sans"
RENEW_GRACE_SECONDS = int(os.environ.get("RENEW_GRACE_SECONDS", "180"))


def secret_path(namespace, name=""):
    return "/api/v1/namespaces/%s/secrets%s" % (namespace, "/" + name if name else "")


def configmap_path(namespace, name=""):
    return "/api/v1/namespaces/%s/configmaps%s" % (namespace, "/" + name if name else "")


def b64(text):
    return base64.b64encode(text.encode()).decode()


def unb64(text):
    return base64.b64decode(text).decode()


def read(path):
    status, body = kube_request("GET", path)
    if status == 404:
        return None
    if status != 200:
        fail("cannot read %s (HTTP %d); check the setup Job RBAC" % (path, status))
    return body


def create(path, body):
    status, _ = kube_request("POST", path, body)
    if status not in (200, 201):
        fail("cannot create %s/%s (HTTP %d)" % (path, body["metadata"]["name"], status))


def patch(path, body):
    status, _ = kube_request("PATCH", path, body)
    if status != 200:
        fail("cannot update %s (HTTP %d)" % (path, status))


def metadata(name, namespace, labels, annotations=None):
    result = {"name": name, "namespace": namespace, "labels": labels}
    if annotations:
        result["annotations"] = annotations
    return result


# --- random secrets


def ensure_secret(spec, labels):
    """Creates spec["name"] in every namespace, with one value per key shared by all of them."""
    name, namespaces = spec["name"], spec["namespaces"]
    existing = {}
    for namespace in namespaces:
        body = read(secret_path(namespace, name))
        if body is not None:
            existing[namespace] = {key: unb64(value) for key, value in (body.get("data") or {}).items()}

    values = {}
    for key in spec["keys"]:
        found = {data[key] for data in existing.values() if key in data}
        if len(found) > 1:
            fail("Secret %s holds different %s values in %s; make them equal or delete all but one"
                 % (name, key, ", ".join(sorted(existing))))
        values[key] = found.pop() if found else None

    for key, source in spec["keys"].items():
        if values[key] is None:
            values[key] = source["value"] if "value" in source else \
                "".join(secrets.choice(ALPHABET) for _ in range(source["random"]))

    for namespace in namespaces:
        data = {key: b64(value) for key, value in values.items()}
        if namespace not in existing:
            create(secret_path(namespace), {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                                            "metadata": metadata(name, namespace, labels), "data": data})
            log("created Secret %s/%s" % (namespace, name))
        elif any(key not in existing[namespace] for key in spec["keys"]):
            patch(secret_path(namespace, name), {"data": data})
            log("added missing keys to Secret %s/%s" % (namespace, name))


# --- internal identities


def openssl(*arguments):
    result = subprocess.run(["openssl", *arguments], capture_output=True, text=True)
    if result.returncode != 0:
        fail("openssl %s failed: %s" % (arguments[0], (result.stderr or result.stdout).strip()))
    return result.stdout


def self_sign(key_path, common_name, sans):
    certificate = key_path + ".crt"
    openssl("req", "-x509", "-new", "-key", key_path, "-sha384", "-days", str(VALIDITY_DAYS),
            "-subj", "/CN=" + common_name,
            "-addext", "subjectAltName=" + ",".join("DNS:" + name for name in sans),
            "-addext", "extendedKeyUsage=serverAuth",
            "-addext", "keyUsage=critical,digitalSignature",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-out", certificate)
    return Path(certificate).read_text()


def ensure_identity(spec, labels, workdir):
    """Returns the certificates clients must trust and, for a renewal, the Secret update to apply
    once they trust the new certificate."""
    name, namespace, sans = spec["name"], spec["namespace"], spec["sans"]
    key_path = os.path.join(workdir, name + ".key")
    body = read(secret_path(namespace, name))
    annotations = {SANS_ANNOTATION: ",".join(sans)}

    if body is None:
        key = openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-384")
        with open(key_path, "w") as file:
            file.write(key)
        certificate = self_sign(key_path, spec["commonName"], sans)
        create(secret_path(namespace), {
            "apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/tls",
            "metadata": metadata(name, namespace, labels, annotations),
            "data": {"tls.crt": b64(certificate), "tls.key": b64(key)}})
        log("created identity %s/%s, SPKI pin %s" % (namespace, name, spki_sha256(certificate)))
        return [certificate], None

    data = body.get("data") or {}
    certificate = unb64(data.get("tls.crt", ""))
    recorded = (body["metadata"].get("annotations") or {}).get(SANS_ANNOTATION, "")
    try:
        expiring = not_after(certificate) - datetime.datetime.now(datetime.timezone.utc) < RENEW_BEFORE
        pin = spki_sha256(certificate)
    except ValueError as error:
        fail("Secret %s/%s does not hold one PEM certificate: %s" % (namespace, name, error))
    if recorded == ",".join(sans) and not expiring:
        return [certificate], None

    with open(key_path, "w") as file:
        file.write(unb64(data["tls.key"]))
    renewed = self_sign(key_path, spec["commonName"], sans)
    if spki_sha256(renewed) != pin:
        fail("renewing %s/%s changed its key" % (namespace, name))
    update = (secret_path(namespace, name), {"metadata": {"annotations": annotations},
                                             "data": {"tls.crt": b64(renewed)}})
    return [certificate, renewed], update


def ensure_trust(spec, certificates, labels):
    bundle = "".join("".join(certificates[name]) for name in spec["certificates"])
    data = {"ca.crt": bundle, "ca.pem": bundle}
    for name in spec["certificates"]:
        data[name + ".crt"] = "".join(certificates[name])
    if len(pem_certificates(bundle)) != sum(len(certificates[name]) for name in spec["certificates"]):
        fail("internal certificates are malformed")
    for namespace in spec["namespaces"]:
        body = read(configmap_path(namespace, spec["name"]))
        if body is None:
            create(configmap_path(namespace), {"apiVersion": "v1", "kind": "ConfigMap",
                                               "metadata": metadata(spec["name"], namespace, labels),
                                               "data": data})
            log("created ConfigMap %s/%s" % (namespace, spec["name"]))
        elif body.get("data") != data:
            patch(configmap_path(namespace, spec["name"]), {"data": data})
            log("updated ConfigMap %s/%s" % (namespace, spec["name"]))


def main():
    os.umask(0o077)
    spec = json.loads(os.environ["SETUP_JSON"])
    labels = spec["labels"]
    for secret in spec["secrets"]:
        ensure_secret(secret, labels)
    certificates = {}
    updates = []
    with tempfile.TemporaryDirectory() as workdir:
        for identity in spec["identities"]:
            trusted, update = ensure_identity(identity, labels, workdir)
            certificates[identity["trustName"]] = trusted
            if update:
                updates.append(update)
    for trust in spec["trust"]:
        ensure_trust(trust, certificates, labels)
    if updates:
        log("trust ConfigMaps hold the old and the renewed certificates; waiting %d s before the "
            "services switch" % RENEW_GRACE_SECONDS)
        time.sleep(RENEW_GRACE_SECONDS)
        for path, body in updates:
            patch(path, body)
            log("renewed identity %s with the same key" % path.rsplit("/", 1)[-1])
        log("restart Hub, Keycloak and PostgreSQL: they load these certificates at startup")
    log("done")


if __name__ == "__main__":
    main()
