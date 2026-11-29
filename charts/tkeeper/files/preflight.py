"""helm test: checks where the local peers run and whether they answer.

Errors (exit 1): peers sharing a node outside the sandbox tier, spot or EKS Auto Mode nodes outside
the sandbox tier, a missing peer pod, a public API that does not answer.
Warnings: shared zones, Karpenter nodes, storage classes that delete volumes, outdated peer pods.

Prints the SPKI pin of every local peer for the cluster manifest.
"""

import json
import os
import ssl
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tkeeper_common  # noqa: E402
from tkeeper_common import configmap_path, kube_request  # noqa: E402

tkeeper_common.LOG_PREFIX = "tkeeper-preflight"
SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
POOL_LABELS = ("cloud.google.com/gke-nodepool", "eks.amazonaws.com/nodegroup", "karpenter.sh/nodepool",
               "kubernetes.azure.com/agentpool")
SPOT_LABELS = {"cloud.google.com/gke-spot": "true", "cloud.google.com/gke-preemptible": "true",
               "eks.amazonaws.com/capacityType": "SPOT", "karpenter.sh/capacity-type": "spot",
               "kubernetes.azure.com/scalesetpriority": "spot"}

errors = []
warnings = []


def get(path):
    status, body = kube_request("GET", path, sa_dir=SA_DIR)
    return body if status == 200 else None


def node_labels(name, cluster_read):
    if not cluster_read:
        return {}
    node = get("/api/v1/nodes/" + name)
    return (node or {}).get("metadata", {}).get("labels", {})


def check_node(peer, labels, sandbox):
    for key, value in SPOT_LABELS.items():
        if labels.get(key) == value:
            (warnings if sandbox else errors).append(
                "peer %d runs on spot capacity (%s=%s); the node can disappear without notice" % (peer, key, value))
    if labels.get("eks.amazonaws.com/compute-type") == "auto":
        (warnings if sandbox else errors).append(
            "peer %d runs on EKS Auto Mode, which replaces nodes at least every 21 days" % peer)
    if "karpenter.sh/nodepool" in labels:
        warnings.append("peer %d runs on Karpenter NodePool %s: set expireAfter: Never and pin the node image"
                        % (peer, labels["karpenter.sh/nodepool"]))


def check_storage(peer, namespace, fullname, cluster_read):
    claim = get("/api/v1/namespaces/%s/persistentvolumeclaims/data-%s-0" % (namespace, fullname))
    if not claim or not cluster_read:
        return
    class_name = claim.get("spec", {}).get("storageClassName")
    if not class_name:
        return
    storage_class = get("/apis/storage.k8s.io/v1/storageclasses/" + class_name)
    if storage_class and storage_class.get("reclaimPolicy", "Delete") != "Retain":
        warnings.append("peer %d volume uses storage class %s with reclaimPolicy %s: deleting the claim deletes "
                        "the peer key state" % (peer, class_name, storage_class.get("reclaimPolicy", "Delete")))


def probe(peer, url, certificate, host, public_mode):
    if public_mode == "self":
        context = ssl.create_default_context(cadata=certificate)
    else:
        context = ssl.create_default_context()
    results = {}
    for name in ("health", "ready"):
        request = urllib.request.Request("%s/v1/keeper/system/%s" % (url, name))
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
    return "unsealed" if results["ready"] == 204 else "sealed or uninitialized"


def main():
    tier = os.environ["TIER"]
    sandbox = tier == "sandbox"
    cluster_read = os.environ.get("CLUSTER_READ") == "true"
    public_mode = os.environ.get("PUBLIC_TLS_MODE", "self")
    peers = json.loads(os.environ["PEERS_JSON"])

    rows = []
    nodes = {}
    zones = {}
    for peer in peers:
        peer_id, namespace, fullname = peer["id"], peer["namespace"], peer["fullname"]
        statefulset = get("/apis/apps/v1/namespaces/%s/statefulsets/%s" % (namespace, fullname))
        status = (statefulset or {}).get("status", {})
        if status.get("updateRevision") and status.get("currentRevision") != status.get("updateRevision"):
            warnings.append("peer %d runs an outdated pod template; delete pod %s-0 when its custodians are "
                            "ready to unseal it" % (peer_id, fullname))

        pod = get("/api/v1/namespaces/%s/pods/%s-0" % (namespace, fullname))
        if not pod:
            errors.append("peer %d pod %s/%s-0 does not exist" % (peer_id, namespace, fullname))
            continue
        for init in pod.get("status", {}).get("initContainerStatuses", []):
            if not init.get("ready"):
                errors.append("peer %d is still in its init container; see kubectl logs -n %s %s-0 -c identity"
                              % (peer_id, namespace, fullname))

        node = pod.get("spec", {}).get("nodeName", "")
        labels = node_labels(node, cluster_read) if node else {}
        zone = labels.get("topology.kubernetes.io/zone", "")
        pool = next((labels[key] for key in POOL_LABELS if key in labels), "")
        nodes.setdefault(node, []).append(peer_id)
        if zone:
            zones.setdefault(zone, []).append(peer_id)
        check_node(peer_id, labels, sandbox)
        check_storage(peer_id, namespace, fullname, cluster_read)

        identity = get(configmap_path(namespace, fullname + "-identity")) or {}
        data = identity.get("data") or {}
        pin = data.get("spki-sha256", "")
        state = "no certificate published"
        if data.get("tls.crt"):
            host = "%s-public.%s.svc" % (fullname, namespace)
            state = probe(peer_id, "https://%s:8080" % host, data["tls.crt"], host, public_mode)
        rows.append((peer_id, node or "-", zone or "-", pool or "-", state, pin or "-"))

    for node, ids in nodes.items():
        if node and len(ids) > 1:
            (warnings if sandbox else errors).append("peers %s share node %s" % (ids, node))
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
