"""Logging, X.509 certificate parsing and Kubernetes API calls shared by the chart scripts."""

import base64
import datetime
import hashlib
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

SA_DIR = "/var/run/secrets/tkeeper"
LOG_PREFIX = "tkeeper"


def log(message):
    print(LOG_PREFIX + ": " + message, flush=True)


def fail(message):
    log("ERROR: " + message)
    sys.exit(1)


# --- minimal DER reader: enough to find SubjectPublicKeyInfo and notAfter in an X.509 certificate


def der_element(data, offset):
    tag = data[offset]
    length = data[offset + 1]
    header = 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or count > 4:
            raise ValueError("unsupported DER length")
        length = int.from_bytes(data[offset + 2:offset + 2 + count], "big")
        header += count
    end = offset + header + length
    if end > len(data):
        raise ValueError("truncated DER element")
    return tag, offset + header, end


def der_children(data, start, end):
    children = []
    offset = start
    while offset < end:
        tag, content, element_end = der_element(data, offset)
        children.append((tag, offset, content, element_end))
        offset = element_end
    return children


def tbs_fields(der):
    _, cert_content, cert_end = der_element(der, 0)
    _, _, tbs_content, tbs_end = der_children(der, cert_content, cert_end)[0]
    fields = der_children(der, tbs_content, tbs_end)
    if fields and fields[0][0] == 0xA0:
        fields = fields[1:]
    # serial, signature, issuer, validity, subject, subjectPublicKeyInfo
    if len(fields) < 6:
        raise ValueError("not an X.509 certificate")
    return fields


def pem_certificates(bundle):
    """Splits a PEM bundle into single certificates."""
    end = "-----END CERTIFICATE-----"
    return [block[block.index("-----BEGIN CERTIFICATE-----"):] + end + "\n"
            for block in bundle.split(end) if "-----BEGIN CERTIFICATE-----" in block]


def pem_to_der(pem):
    lines = [line.strip() for line in pem.strip().splitlines()]
    if not lines or lines[0] != "-----BEGIN CERTIFICATE-----" or lines[-1] != "-----END CERTIFICATE-----":
        raise ValueError("expected exactly one PEM certificate")
    if sum(1 for line in lines if line.startswith("-----BEGIN")) != 1:
        raise ValueError("expected exactly one PEM certificate")
    return base64.b64decode("".join(lines[1:-1]), validate=True)


def spki_sha256(pem):
    der = pem_to_der(pem)
    _, start, _, end = tbs_fields(der)[5]
    return base64.b64encode(hashlib.sha256(der[start:end]).digest()).decode()


def not_after(pem):
    der = pem_to_der(pem)
    _, _, content, end = tbs_fields(der)[3]
    tag, _, value_start, value_end = der_children(der, content, end)[1]
    text = der[value_start:value_end].decode()
    pattern = "%y%m%d%H%M%SZ" if tag == 0x17 else "%Y%m%d%H%M%SZ"
    return datetime.datetime.strptime(text, pattern).replace(tzinfo=datetime.timezone.utc)


# --- Kubernetes API


def kube_request(method, path, body=None, sa_dir=SA_DIR):
    with open(os.path.join(sa_dir, "token")) as file:
        token = file.read().strip()
    host = os.environ["KUBERNETES_SERVICE_HOST"]
    port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
    if ":" in host:
        host = "[" + host + "]"
    request = urllib.request.Request("https://%s:%s%s" % (host, port, path), method=method)
    request.add_header("Authorization", "Bearer " + token)
    request.add_header("Accept", "application/json")
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/merge-patch+json" if method == "PATCH" else "application/json")
    context = ssl.create_default_context(cafile=os.path.join(sa_dir, "ca.crt"))
    try:
        with urllib.request.urlopen(request, data=data, context=context, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, {}


def configmap_path(namespace, name):
    return "/api/v1/namespaces/%s/configmaps/%s" % (namespace, name)
