"""Check live placement, persistent storage, TLS, identity and service readiness."""

import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import configmap_path, kube_request, spki_sha256  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-preflight"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
POOL_LABELS = ("cloud.google.com/gke-nodepool", "eks.amazonaws.com/nodegroup", "karpenter.sh/nodepool",
               "kubernetes.azure.com/agentpool")
PQ_GROUP = "X25519MLKEM768"

errors = []
warnings = []


def get(path):
    status, body = kube_request("GET", path, sa_dir=SA_DIR)
    if status != 200:
        errors.append("cannot read %s (HTTP %s)" % (path, status))
        return None
    return body


def check_node(peer, labels, evaluation):
    for key, value in json.loads(os.environ["EXCLUDED_NODES"]).items():
        if labels.get(key) == value:
            (warnings if evaluation else errors).append(
                "peer %d runs on replaceable capacity (%s=%s)" % (peer, key, value))
    if "karpenter.sh/nodepool" in labels:
        warnings.append("peer %d runs on Karpenter NodePool %s: set expireAfter: Never and pin the node image"
                        % (peer, labels["karpenter.sh/nodepool"]))


def check_storage(namespace, fullname, cluster_read, evaluation):
    claim = get("/api/v1/namespaces/%s/persistentvolumeclaims/data-%s-0" % (namespace, fullname))
    if not claim:
        return
    if claim["metadata"].get("deletionTimestamp") or claim["status"]["phase"] != "Bound":
        errors.append("%s has no stable volume binding" % fullname)
        return
    if not cluster_read:
        return
    volume = get("/api/v1/persistentvolumes/" + claim["spec"]["volumeName"])
    if not volume:
        return
    spec = volume["spec"]
    if spec.get("claimRef", {}).get("uid") != claim["metadata"]["uid"]:
        errors.append("%s volume is bound to another claim" % fullname)
    if spec.get("persistentVolumeReclaimPolicy") != "Retain":
        (warnings if evaluation else errors).append("%s volume must use reclaimPolicy Retain" % fullname)


def probe(peer, url, certificate, host, public_mode):
    if public_mode == "self":
        context = ssl.create_default_context(cadata=certificate)
    else:
        context = ssl.create_default_context()
        if os.path.exists("/etc/tkeeper/extra/ca.pem"):
            context.load_verify_locations("/etc/tkeeper/extra/ca.pem")
    results = {}
    for name in ("health", "ready"):
        request = urllib.request.Request("%s/%sz" % (url, name))
        try:
            with urllib.request.urlopen(request, context=context, timeout=10) as response:
                results[name] = response.status
        except urllib.error.HTTPError as error:
            results[name] = error.code
        except (OSError, ssl.SSLError) as error:
            results[name] = str(error)
    if results["health"] != 204:
        errors.append("peer %d public API %s does not answer health checks: %s" % (peer, host, results["health"]))
        return "unreachable"
    if results["ready"] not in (204, 503):
        errors.append("peer %d readiness probe failed: %s" % (peer, results["ready"]))
        return "unknown"
    return "unsealed" if results["ready"] == 204 else "sealed or uninitialized"


def check_service(name, url, cafile):
    """Calls an internal HTTPS endpoint, trusting only that service's own certificate."""
    context = ssl.create_default_context(cafile=cafile)
    try:
        with urllib.request.urlopen(urllib.request.Request(url), context=context, timeout=10) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        errors.append("%s answered %s with HTTP %d" % (name, url, error.code))
    except (OSError, ssl.SSLError, ValueError) as error:
        errors.append("%s is unreachable at %s: %s" % (name, url, error))
    return None


def check_key_exchange(name, host, port, cafile=None, starttls=None):
    """Offers X25519MLKEM768 as the only group: the handshake completes only if the server accepts it.
    With cafile, the server must also present that certificate for host."""
    command = ["openssl", "s_client", "-connect", "%s:%d" % (host, port), "-servername", host,
               "-tls1_3", "-groups", PQ_GROUP, "-brief"]
    if cafile:
        command += ["-CAfile", cafile, "-verify_return_error", "-verify_hostname", host]
    if starttls:
        command += ["-starttls", starttls]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as error:
        errors.append("%s at %s:%d: cannot test key exchange: %s" % (name, host, port, error))
        return
    output = result.stdout + result.stderr
    if result.returncode == 0 and ("Negotiated TLS1.3 group: " + PQ_GROUP) in output:
        print("%s: %s key exchange" % (name, PQ_GROUP))
        return
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = next((line for line in reversed(lines) if "error" in line or "alert" in line), lines[-1] if lines else "no output")
    if any(reason in output for reason in ("Name or service not known", "Connection refused", "timed out")):
        errors.append("%s is unreachable at %s:%d: %s" % (name, host, port, detail))
    elif "certificate verify failed" in output:
        errors.append("%s at %s:%d does not present its internal certificate: %s" % (name, host, port, detail))
    else:
        errors.append("%s at %s:%d does not accept %s key exchange: %s" % (name, host, port, PQ_GROUP, detail))


def check_components():
    trust = os.environ.get("TRUST_DIR", "/etc/tkeeper/trust")
    hub = os.environ.get("HUB_URL")
    if hub and check_service("Hub", hub + "/q/health/ready", os.path.join(trust, "hub.crt")) is not None:
        print("hub: ready, internal certificate verified")
    if hub:
        host = urllib.parse.urlsplit(hub).hostname
        check_key_exchange("hub", host, 8443, os.path.join(trust, "hub.crt"))
        check_key_exchange("hub web", host, 4173, os.path.join(trust, "hub.crt"))
    postgres = os.environ.get("POSTGRES_HOST")
    if postgres:
        check_key_exchange("postgres", postgres, 5432, os.path.join(trust, "postgres.crt"), "postgres")
    keycloak = os.environ.get("KEYCLOAK_URL")
    if keycloak:
        discovery = check_service("Keycloak", keycloak + "/.well-known/openid-configuration",
                                  os.path.join(trust, "keycloak.crt"))
        if discovery is not None:
            expected = os.environ.get("KEYCLOAK_ISSUER")
            if discovery.get("issuer") != expected:
                errors.append("Keycloak announces issuer %s, keepers expect %s"
                              % (discovery.get("issuer"), expected))
            else:
                print("keycloak: issuer %s, internal certificate verified" % expected)


def main():
    evaluation = os.environ.get("EVALUATION") == "true"
    cluster_read = os.environ.get("CLUSTER_READ") == "true"
    public_mode = os.environ.get("PUBLIC_TLS_MODE", "self")
    peers = json.loads(os.environ["PEERS_JSON"])

    rows = []
    nodes = {}
    zones = {}
    for peer in peers:
        peer_id, namespace, fullname = peer["id"], peer["namespace"], peer["fullname"]
        statefulset = get("/apis/apps/v1/namespaces/%s/statefulsets/%s" % (namespace, fullname))
        pod = get("/api/v1/namespaces/%s/pods/%s-0" % (namespace, fullname))
        if not pod:
            errors.append("peer %d pod %s/%s-0 does not exist" % (peer_id, namespace, fullname))
            continue

        target_revision = (statefulset or {}).get("status", {}).get("updateRevision")
        pod_revision = pod.get("metadata", {}).get("labels", {}).get("controller-revision-hash")
        if target_revision and pod_revision and pod_revision != target_revision:
            warnings.append("peer %d runs an outdated pod template; delete pod %s-0 now if it is not initialized, "
                            "otherwise when its custodians are ready to unseal it" % (peer_id, fullname))

        for init in pod.get("status", {}).get("initContainerStatuses", []):
            if not init.get("ready"):
                errors.append("peer %d is still in its init container; see kubectl logs -n %s %s-0 -c identity"
                              % (peer_id, namespace, fullname))

        node = pod.get("spec", {}).get("nodeName", "")
        if not node:
            errors.append("peer %d is unscheduled" % peer_id)
        worker = get("/api/v1/nodes/" + node) if node and cluster_read else None
        labels = (worker or {}).get("metadata", {}).get("labels", {})
        zone = labels.get("topology.kubernetes.io/zone", "")
        pool = next((labels[key] for key in POOL_LABELS if key in labels), "")
        nodes.setdefault(node, []).append(peer_id)
        if zone:
            zones.setdefault(zone, []).append(peer_id)
        check_node(peer_id, labels, evaluation)
        check_storage(namespace, fullname, cluster_read, evaluation)

        identity = get(configmap_path(namespace, fullname + "-identity")) or {}
        data = identity.get("data") or {}
        pin = data.get("spki-sha256", "")
        state = "no certificate published"
        if not data.get("tls.crt") or not pin:
            errors.append("peer %d has no published identity" % peer_id)
        elif spki_sha256(data["tls.crt"]) != pin or (peer["pin"] and peer["pin"] != pin):
            errors.append("peer %d identity does not match the recorded pin" % peer_id)
        else:
            host = "%s-public.%s.svc" % (fullname, namespace)
            state = probe(peer_id, "https://%s:8080" % host, data["tls.crt"], host, public_mode)
            if state != "unreachable":
                check_key_exchange("peer %d" % peer_id, host, 8080)
        rows.append((peer_id, node or "-", zone or "-", pool or "-", state, pin or "-"))

    if os.environ.get("POSTGRES_HOST"):
        check_storage(os.environ["NAMESPACE"], os.environ["POSTGRES_HOST"].split(".")[0], cluster_read, evaluation)
    check_components()

    for node, ids in nodes.items():
        if node and len(ids) > 1:
            (warnings if evaluation else errors).append("peers %s share node %s" % (ids, node))
    for zone, ids in zones.items():
        if len(ids) > 1:
            warnings.append("peers %s share zone %s" % (ids, zone))

    print("peer  node  zone  pool  state  spki-sha256")
    for row in rows:
        print("  ".join(str(value) for value in row))
    for message in warnings:
        print("WARNING: " + message)
    for message in errors:
        print("ERROR: " + message)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
