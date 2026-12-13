"""Let's Encrypt's test server (Pebble) and an authoritative DNS server (BIND) for the edge test hosts, in the cluster.

BIND serves the zone of the test hosts and accepts TSIG-signed updates, as a company's own DNS server would. Pebble
resolves names through it and validates HTTP-01 and DNS-01 challenges for real. Its certificates last a few
minutes, so cert-manager renews them while the test runs.
"""

import base64
import hashlib
import json
import secrets
import ssl
import subprocess
import tempfile
from pathlib import Path

from maintenance import wait_for


NAMESPACE = "acme-test"
PEBBLE_IMAGE = "ghcr.io/letsencrypt/pebble:2.10.3@sha256:0c81f05db371f436c97fb894bd6d2ab8fc9c8e2ce40f8bef8a8e15941bcd75ef"
BIND_IMAGE = "docker.io/ubuntu/bind9:9.20-26.04_stable@sha256:c5361e04a32e46560f44b7a5bb6137ae3ffe9aee6c8102a554dd104360307017"
CERTIFICATE_SECONDS = 180
TSIG_KEY = "tkeeper-acme"
PEBBLE = f"pebble.{NAMESPACE}.svc"

ROOT = r'''
import os, ssl, urllib.request
context = ssl.create_default_context(cadata=os.environ["PEBBLE_CA"])
print(urllib.request.urlopen("https://%s:15000/roots/0" % os.environ["PEBBLE"], context=context, timeout=20).read().decode())
'''


def apply(kubectl, *documents):
    subprocess.run([*kubectl, "apply", "-f", "-"], input=json.dumps({"apiVersion": "v1", "kind": "List",
                                                                     "items": list(documents)}),
                   text=True, check=True, timeout=120, stdout=subprocess.DEVNULL)


def listener_certificate():
    """A CA for Pebble's own HTTPS listener and a certificate for its Service name, as PEM strings."""
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        key = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
        subprocess.run(["openssl", "req", "-x509", *key, "-days", "1", "-subj", "/CN=Pebble listener CA",
                        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                        "-keyout", str(folder / "ca.key"), "-out", str(folder / "ca.crt")], check=True, capture_output=True)
        subprocess.run(["openssl", "req", "-new", *key, "-subj", "/CN=" + PEBBLE, "-keyout", str(folder / "tls.key"),
                        "-out", str(folder / "tls.csr")], check=True, capture_output=True)
        (folder / "ext").write_text(f"subjectAltName=DNS:{PEBBLE}\nbasicConstraints=critical,CA:FALSE\n"
                                     "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                                     "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        subprocess.run(["openssl", "x509", "-req", "-in", str(folder / "tls.csr"), "-days", "1",
                        "-CA", str(folder / "ca.crt"), "-CAkey", str(folder / "ca.key"), "-CAcreateserial",
                        "-extfile", str(folder / "ext"), "-out", str(folder / "tls.crt")], check=True, capture_output=True)
        return {name: (folder / name).read_text() for name in ("ca.crt", "tls.crt", "tls.key")}


def service(name, ports):
    return {"apiVersion": "v1", "kind": "Service", "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {"selector": {"app": name}, "ports": ports}}


def deployment(name, spec):
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                     "template": {"metadata": {"labels": {"app": name}}, "spec": spec}}}


def cluster_ip(kubectl, name, namespace=NAMESPACE, selector=None):
    target = ["service", "-l", selector] if selector else ["service", name]
    path = "{.items[0].spec.clusterIP}" if selector else "{.spec.clusterIP}"
    return subprocess.run([*kubectl, "-n", namespace, "get", *target, "-o", "jsonpath=" + path],
                          capture_output=True, text=True, check=True).stdout


def start(kubectl, tools, zone, hosts, edge_address):
    """Runs BIND for `zone` with `hosts` pointing at the edge, points the cluster's DNS at it, and starts Pebble.
    Returns what the chart and the DNS provider steps need."""
    subprocess.run([*kubectl, "create", "namespace", NAMESPACE], check=True, capture_output=True)
    apply(kubectl, service("bind", [{"name": "dns", "port": 53, "protocol": "UDP"},
                                    {"name": "dns-tcp", "port": 53, "protocol": "TCP"}]),
          service("pebble", [{"name": "acme", "port": 14000}, {"name": "management", "port": 15000}]))
    nameserver = cluster_ip(kubectl, "bind")
    tsig = base64.b64encode(secrets.token_bytes(32)).decode()
    records = "\n".join(f"{host.removesuffix('.' + zone)} IN A {edge_address}" for host in hosts)
    named = (
        'options { directory "/var/cache/bind"; listen-on { any; }; listen-on-v6 { none; }; allow-query { any; };\n'
        '  recursion no; dnssec-validation no; };\n'
        f'key "{TSIG_KEY}" {{ algorithm hmac-sha256; secret "{tsig}"; }};\n'
        f'zone "{zone}" {{ type primary; file "/zones/{zone}"; '
        f'update-policy {{ grant {TSIG_KEY} zonesub TXT; }}; }};\n'
    )
    zonefile = (f"$TTL 30\n@ IN SOA ns.{zone}. hostmaster.{zone}. 1 60 60 600 30\n@ IN NS ns.{zone}.\n"
                f"ns IN A {nameserver}\n{records}\n")
    listener = listener_certificate()
    pebble = {"pebble": {
        "listenAddress": "0.0.0.0:14000", "managementListenAddress": "0.0.0.0:15000",
        "certificate": "/tls/tls.crt", "privateKey": "/tls/tls.key", "httpPort": 80, "tlsPort": 443,
        "ocspResponderURL": "", "externalAccountBindingRequired": False, "retryAfter": {"authz": 3, "order": 5},
        "keyAlgorithm": "ecdsa",
        "profiles": {"default": {"description": "short-lived, to see renewal", "validityPeriod": CERTIFICATE_SECONDS}},
    }}
    apply(kubectl,
          {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "bind", "namespace": NAMESPACE},
           "data": {"named.conf": named, zone: zonefile}},
          {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "pebble", "namespace": NAMESPACE},
           "data": {"pebble.json": json.dumps(pebble)}},
          {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "pebble-tls", "namespace": NAMESPACE},
           "stringData": {"tls.crt": listener["tls.crt"], "tls.key": listener["tls.key"]}},
          deployment("bind", {
              "initContainers": [{"name": "zone", "image": tools, "command": [
                  "python3", "-c", f"import shutil; shutil.copy('/config/{zone}', '/zones/{zone}')"],
                  "volumeMounts": [{"name": "config", "mountPath": "/config"}, {"name": "zones", "mountPath": "/zones"}]}],
              "containers": [{"name": "bind", "image": BIND_IMAGE, "command": ["/usr/sbin/named", "-g", "-c",
                                                                               "/config/named.conf"],
                              "volumeMounts": [{"name": "config", "mountPath": "/config"},
                                               {"name": "zones", "mountPath": "/zones"}]}],
              "volumes": [{"name": "config", "configMap": {"name": "bind"}}, {"name": "zones", "emptyDir": {}}]}),
          deployment("pebble", {
              "containers": [{"name": "pebble", "image": PEBBLE_IMAGE,
                              "args": ["-config", "/config/pebble.json", "-dnsserver", nameserver + ":53"],
                              "env": [{"name": "PEBBLE_VA_NOSLEEP", "value": "1"},
                                      {"name": "PEBBLE_WFE_NONCEREJECT", "value": "0"}],
                              "volumeMounts": [{"name": "config", "mountPath": "/config"},
                                               {"name": "tls", "mountPath": "/tls"}]}],
              "volumes": [{"name": "config", "configMap": {"name": "pebble"}},
                          {"name": "tls", "secret": {"secretName": "pebble-tls"}}]}))
    resolve_zone_through(kubectl, zone, nameserver)
    for name in ("bind", "pebble"):
        subprocess.run([*kubectl, "-n", NAMESPACE, "rollout", "status", "deployment/" + name, "--timeout=180s"],
                       check=True, timeout=200)
    print(f"Pebble and BIND serve {zone}; the cluster resolves it through BIND", flush=True)
    return {"server": f"https://{PEBBLE}:14000/dir", "caBundle": listener["ca.crt"],
            "dnsServer": nameserver + ":53", "tsigKeyName": TSIG_KEY, "tsigSecret": tsig}


def resolve_zone_through(kubectl, zone, nameserver):
    """k3s CoreDNS imports server blocks from coredns-custom, the way a company forwards its zone to its DNS."""
    apply(kubectl, {"apiVersion": "v1", "kind": "ConfigMap",
                    "metadata": {"name": "coredns-custom", "namespace": "kube-system"},
                    "data": {"acme-test.server": f"{zone}:53 {{\n    forward . {nameserver}\n}}\n"}})
    subprocess.run([*kubectl, "-n", "kube-system", "rollout", "restart", "deployment/coredns"], check=True,
                   capture_output=True)
    subprocess.run([*kubectl, "-n", "kube-system", "rollout", "status", "deployment/coredns", "--timeout=120s"],
                   check=True, timeout=150)


def root(kubectl, tools, acme):
    """Pebble's root certificate: the authority its issued certificates chain to."""
    return subprocess.run([*kubectl, "-n", NAMESPACE, "run", "pebble-root", "--rm", "-i", "--restart=Never", "--quiet",
                           "--image", tools, "--env", "PEBBLE=" + PEBBLE, "--env", "PEBBLE_CA=" + acme["caBundle"],
                           "--", "python3", "-I", "-c", ROOT], stdout=subprocess.PIPE, text=True, check=True,
                          timeout=180).stdout


def served(kubectl, namespace, secret):
    """SHA-256 of the leaf certificate in a TLS Secret, as hex."""
    data = json.loads(subprocess.run([*kubectl, "-n", namespace, "get", "secret", secret, "-o", "json"],
                                     capture_output=True, text=True, check=True).stdout)["data"]
    leaf = base64.b64decode(data["tls.crt"]).decode().split("-----END CERTIFICATE-----")[0] + "-----END CERTIFICATE-----\n"
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf)).hexdigest()


def certificate_ready(kubectl, namespace, name):
    certificate = json.loads(subprocess.run([*kubectl, "-n", namespace, "get", "certificate", name, "-o", "json"],
                                            capture_output=True, text=True, check=True).stdout)
    conditions = {c["type"]: c["status"] for c in certificate.get("status", {}).get("conditions", [])}
    return conditions.get("Ready") == "True" and conditions.get("Issuing") != "True"


def wait_renewal(kubectl, namespace, name, secret, before):
    """Waits until cert-manager has replaced the certificate on its own. Returns the new leaf's SHA-256."""
    renewed = wait_for("cert-manager to renew the certificate", lambda: (
        certificate_ready(kubectl, namespace, name) and served(kubectl, namespace, secret) != before
        and served(kubectl, namespace, secret)), timeout=CERTIFICATE_SECONDS * 2)
    print("cert-manager renewed the certificate before it expired", flush=True)
    return renewed
