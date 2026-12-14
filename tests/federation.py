"""Organizations a and b of one federation, each with its own release, Keycloak, Hub and two peers.

Every keeper accepts both Keycloaks; b's tokens carry a subject prefix, and each organization's keepers cap
the other's issuer. The organizations exchange peer certificates the way the install notes describe, each
initializes only its own peers through its own Hub, a's Hub creates a key and signs 3 of 4, and b's Hub is
refused keys and signatures.
"""

import json
import secrets
import subprocess
import tempfile
from pathlib import Path

from edge import prerequisite, run_steps
from maintenance import configmap, hub_session, initialize, wait_for


PARTIES = {"a": (1, 2), "b": (3, 4)}
PEERS = 4
SSO = {name: f"https://demo-keycloak.party-{name}.svc:8443" for name in PARTIES}
# On each organization's keepers, the cap on the other organization's issuer.
PARTNER_LIMIT = {"a": ["tkeeper.key.*.public", "tkeeper.key.*.verify"],
                 "b": ["tkeeper.dkg.*", "tkeeper.key.*.public", "tkeeper.key.*.sign", "tkeeper.key.*.verify"]}
SHARED = prerequisite("federation-secrets")["values"]
EXPOSED = {"type": "LoadBalancer", "loadBalancerSourceRanges": ["10.0.0.0/8"]}
# k3s serves every LoadBalancer port from the one node, so only peer 1 is exposed.


def party(name):
    return f"party-{name}"


def owner(peer):
    return next(name for name, peers in PARTIES.items() if peer in peers)


def namespaces(values):
    return {"key": "kubernetes.io/metadata.name", "operator": "In", "values": values}


def issuers(name):
    """Same issuers and order in both organizations: a's Keycloak first, then b's with a prefix. Each caps the other."""
    entries = []
    for issuer in PARTIES:
        bounds = {"subjectPrefix": "b:"} if issuer == "b" else {}
        if issuer != name:
            bounds["limit"] = PARTNER_LIMIT[name]
        if issuer == name:
            entries.append({"bundled": True, **bounds})
        else:
            entries.append({"issuer": f"https://sso.party-{issuer}.test/realms/tkeeper", "preset": "keycloak",
                            "keycloakClient": "tkeeper", "audience": "tkeeper",
                            "jwksUrl": SSO[issuer] + "/realms/tkeeper/protocol/openid-connect/certs",
                            "discoveryUrl": SSO[issuer] + "/realms/tkeeper", **bounds})
    return entries


def party_values(name, other_keycloak=None, identities=None):
    peers = []
    for peer in range(1, PEERS + 1):
        entry = {"id": peer, "namespace": party(owner(peer))}
        if owner(peer) != name:
            workload, ns = f"demo-{peer}", party(owner(peer))
            entry.update(internalUrl=f"https://{workload}-internal.{ns}.svc:9090",
                         publicUrl=f"https://{workload}-public.{ns}.svc:8080")
            if identities:
                entry.update(certificate=identities[peer]["tls.crt"], spkiSha256=identities[peer]["spki-sha256"])
        else:
            if peer == 1:
                entry.update(internal={"service": EXPOSED}, public={"service": EXPOSED})
            if identities:
                entry["spkiSha256"] = identities[peer]["spki-sha256"]
        peers.append(entry)
    others = [party(other) for other in PARTIES if other != name]
    keeper_pods = {"tkeeper.org/cluster": "demo", "app.kubernetes.io/name": "tkeeper"}
    values = {
        "setup": "federation",
        "party": name,
        "cluster": {"name": "demo", "peers": peers},
        "bootToken": {"existingSecret": SHARED["bootToken.existingSecret"]},
        "hub": {"host": f"hub.party-{name}.test", "oci": {"existingSecret": SHARED["hub.oci.existingSecret"]}},
        "keycloak": {"enabled": True, "host": f"sso.party-{name}.test"},
        "edge": {"tls": {"mode": "own"}},
        "auth": {"issuers": issuers(name)},
        "authority": {"arbitrary": True},
        "networkPolicy": {
            "internal": {"from": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                   "podSelector": {"matchLabels": keeper_pods}}]},
            "public": {"from": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                 "podSelector": {"matchLabels": {"app.kubernetes.io/component": "hub"}}}]},
            "egress": {
                "remotePeers": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                 "podSelector": {"matchLabels": keeper_pods}}],
                "internet": {"to": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                     "podSelector": {"matchLabels": {"app.kubernetes.io/component": "keycloak"}}}],
                             "ports": [8443]},
            },
        },
    }
    if other_keycloak:
        values["trust"] = {"caBundle": other_keycloak}
    return values


def published(kubectl, name):
    """The identity ConfigMap once the peer's init container has filled it in."""
    result = subprocess.run([*kubectl, "get", "configmap/" + name, "-o", "json"], capture_output=True, text=True,
                            timeout=30)
    if result.returncode:
        return None
    data = json.loads(result.stdout).get("data") or {}
    return data if data.get("spki-sha256") and data.get("tls.crt") else None


def deploy_federation(kubectl, kubeconfig, chart, base_values, run_with_diagnostics):
    def scoped(name):
        return (*kubectl, "-n", party(name))

    def helm(name, verb, values, *extra):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as overlay:
            json.dump(values, overlay)
            overlay.flush()
            subprocess.run(["helm", "--kubeconfig", str(kubeconfig), "-n", party(name), verb, "wizard", str(chart),
                            *base_values, "-f", overlay.name, "--hide-notes", *extra], check=True, timeout=360)

    handed_over = {"bootToken": secrets.token_urlsafe(36), "registryPassword": secrets.token_urlsafe(24)}
    for name in PARTIES:
        run_steps(prerequisite("federation-secrets")["steps"], handed_over, kubectl, kubectl,
                  {"partyNamespaces": [{"namespace": party(name)}]})
    print("Both organizations created the shared Secrets with the landing's commands", flush=True)

    def replace_peer(peer):
        pod, ns = f"pod/demo-{peer}-0", owner(peer)
        subprocess.run([*scoped(ns), "delete", pod, "--wait=true"], check=True, timeout=120)
        wait_for(f"a replacement for {pod}", lambda: subprocess.run(
            [*scoped(ns), "get", pod, "-o", "name"], capture_output=True, timeout=30).returncode == 0, timeout=120)
        subprocess.run([*scoped(ns), "wait", pod, "--timeout=300s",
                        '--for=jsonpath={.status.containerStatuses[?(@.name=="keeper")].started}=true'],
                       check=True, timeout=320)

    def keycloak_certificate(name):
        subprocess.run([*scoped(name), "rollout", "status", "deployment/demo-keycloak", "--timeout=480s"],
                       check=True, timeout=500)
        return configmap(scoped(name), "demo-internal-trust")["keycloak.crt"]

    def flow():
        helm("a", "install", party_values("a"))
        keycloak = {"a": keycloak_certificate("a")}
        helm("b", "install", party_values("b", keycloak["a"]))
        keycloak["b"] = keycloak_certificate("b")
        print("Each organization runs its own Keycloak and Hub", flush=True)

        run_steps(prerequisite("peer-exposure")["steps"], {"cluster": "demo"}, kubectl, kubectl,
                  {"localPeers": [{"peer": "1", "peerNamespace": party("a")}]})
        print("Organization a exposed peer 1 through LoadBalancers with the landing's commands", flush=True)

        identities = {}
        for peer in range(1, PEERS + 1):
            identities[peer] = wait_for(f"peer {peer} to publish its certificate",
                                        lambda: published(scoped(owner(peer)), f"demo-{peer}-identity"), timeout=180)
        print("Every peer published its certificate", flush=True)

        for name in PARTIES:
            other = next(o for o in PARTIES if o != name)
            helm(name, "upgrade", party_values(name, keycloak[other], identities))
        for name, peers in PARTIES.items():
            for peer in peers:
                replace_peer(peer)
            subprocess.run([*scoped(name), "rollout", "status", "deployment/demo-hub", "--timeout=480s"],
                           check=True, timeout=500)
            test = subprocess.run(["helm", "--kubeconfig", str(kubeconfig), "-n", party(name), "test", "wizard",
                                   "--logs", "--timeout", "180s"], check=True, timeout=240, capture_output=True,
                                  text=True)
            print(test.stdout, flush=True)
            if "outdated pod template" in test.stdout:
                raise RuntimeError(f"organization {name} still runs a peer template from before the exchange")
        print("Peers accepted the exchanged certificates and both organizations passed helm test", flush=True)

        trust = {name: configmap(scoped(name), "demo-internal-trust")["ca.pem"] for name in PARTIES}
        initialize(scoped("a"), PEERS, sso=SSO["a"], trust=trust["a"], peers=(), refuse=PARTIES["b"])
        b, shares = initialize(scoped("b"), PEERS, sso=SSO["b"], trust=trust["b"], peers=PARTIES["b"],
                               refuse=PARTIES["a"])
        credentials, _ = initialize(scoped("a"), PEERS, sso=SSO["a"], trust=trust["a"], peers=PARTIES["a"])
        print("Each organization initialized only its own peers through its own Hub; keepers refused the other's",
              flush=True)
        hub_session(scoped("a"), trust=trust["a"], sso=SSO["a"], count=PEERS, credentials=credentials,
                    createKey=True)
        print("Organization a's Hub created a key on all four peers and signed 3 of 4", flush=True)
        hub_session(scoped("b"), trust=trust["b"], sso=SSO["b"], count=PEERS, credentials=b, limited=True)
        print("Keepers of organization a refused b's Hub a new key and a signature", flush=True)

        replace_peer(3)
        hub_session(scoped("a"), trust=trust["a"], sso=SSO["a"], count=PEERS, credentials=credentials,
                    refuseUnseal={"3": shares["3"]}, sign=False)
        hub_session(scoped("b"), trust=trust["b"], sso=SSO["b"], count=PEERS, credentials=b,
                    unseal={"3": shares["3"]}, limited=True)
        hub_session(scoped("a"), trust=trust["a"], sso=SSO["a"], count=PEERS, credentials=credentials)
        print("Organization b unsealed its restarted peer through its own Hub, a could not, and a signed with it",
              flush=True)

    run_with_diagnostics(flow, [(party(owner(peer)), f"demo-{peer}") for peer in range(1, PEERS + 1)])
