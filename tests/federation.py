"""Three parties of one federation, each with its own release, Hub and peer, in separate namespaces.

Party 1 bundles Keycloak; parties 2 and 3 accept its tokens as their external issuer. The parties
exchange peer certificates the way the install notes describe, then sign through every party's Hub.
"""

import json
import secrets
import subprocess
import tempfile
from pathlib import Path

from edge import prerequisite, run_steps
from maintenance import configmap, hub_session, initialize, wait_for


PARTIES = (1, 2, 3)
ISSUER = "https://sso.party-1.test/realms/tkeeper"
SSO = "https://demo-keycloak.party-1.svc:8443"
SHARED = prerequisite("federation-secrets")["values"]
EXPOSED = {"type": "LoadBalancer", "loadBalancerSourceRanges": ["10.0.0.0/8"]}


def party(index):
    return f"party-{index}"


def namespaces(values):
    return {"key": "kubernetes.io/metadata.name", "operator": "In", "values": values}


def party_values(index, keycloak_certificate=None, identities=None):
    peers = []
    for peer in PARTIES:
        entry = {"id": peer, "namespace": party(peer)}
        if peer != index:
            name, ns = f"demo-{peer}", party(peer)
            entry.update(internalUrl=f"https://{name}-internal.{ns}.svc:9090",
                         publicUrl=f"https://{name}-public.{ns}.svc:8080")
            if identities:
                entry.update(certificate=identities[peer]["tls.crt"], spkiSha256=identities[peer]["spki-sha256"])
        else:
            if index == 1:
                entry.update(internal={"service": EXPOSED}, public={"service": EXPOSED})
            if identities:
                entry["spkiSha256"] = identities[peer]["spki-sha256"]
        peers.append(entry)
    others = [party(peer) for peer in PARTIES if peer != index]
    keeper_pods = {"tkeeper.org/cluster": "demo", "app.kubernetes.io/name": "tkeeper"}
    values = {
        "setup": "federation",
        "localPeers": [index],
        "cluster": {"name": "demo", "threshold": 2, "peers": peers},
        "bootToken": {"existingSecret": SHARED["bootToken.existingSecret"]},
        "hub": {"host": f"hub.party-{index}.test", "oci": {"existingSecret": SHARED["hub.oci.existingSecret"]}},
        "authority": {"arbitrary": True},
        "networkPolicy": {
            "internal": {"from": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                   "podSelector": {"matchLabels": keeper_pods}}]},
            "public": {"from": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                 "podSelector": {"matchLabels": {"app.kubernetes.io/component": "hub"}}}]},
            "egress": {"remotePeers": [{"namespaceSelector": {"matchExpressions": [namespaces(others)]},
                                        "podSelector": {"matchLabels": keeper_pods}}]},
        },
    }
    if index == 1:
        values["keycloak"] = {"enabled": True, "host": "sso.party-1.test"}
        values["auth"] = {"issuers": [{"bundled": True}]}
    else:
        values["keycloak"] = {"enabled": False}
        values["trust"] = {"caBundle": keycloak_certificate}
        values["auth"] = {"issuers": [{
            "issuer": ISSUER, "preset": "keycloak", "keycloakClient": "tkeeper", "audience": "tkeeper",
            "jwksUrl": SSO + "/realms/tkeeper/protocol/openid-connect/certs", "discoveryUrl": SSO + "/realms/tkeeper",
        }]}
        values["networkPolicy"]["egress"]["internet"] = {
            "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": party(1)}},
                    "podSelector": {"matchLabels": {"app.kubernetes.io/component": "keycloak"}}}],
            "ports": [8443],
        }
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
    def scoped(index):
        return (*kubectl, "-n", party(index))

    def helm(index, verb, values, *extra):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as overlay:
            json.dump(values, overlay)
            overlay.flush()
            subprocess.run(["helm", "--kubeconfig", str(kubeconfig), "-n", party(index), verb, "wizard", str(chart),
                            *base_values, "-f", overlay.name, "--hide-notes", *extra], check=True, timeout=360)

    handed_over = {"bootToken": secrets.token_urlsafe(36), "registryPassword": secrets.token_urlsafe(24)}
    for index in PARTIES:
        run_steps(prerequisite("federation-secrets")["steps"], handed_over, kubectl, kubectl,
                  {"partyNamespaces": [{"namespace": party(index)}]})
    print("Every party created the shared Secrets with the landing's commands", flush=True)

    def replace_peer(index):
        pod = f"pod/demo-{index}-0"
        subprocess.run([*scoped(index), "delete", pod, "--wait=true"], check=True, timeout=120)
        wait_for(f"a replacement for {pod}", lambda: subprocess.run(
            [*scoped(index), "get", pod, "-o", "name"], capture_output=True, timeout=30).returncode == 0, timeout=120)
        subprocess.run([*scoped(index), "wait", pod, "--timeout=300s",
                        '--for=jsonpath={.status.containerStatuses[?(@.name=="keeper")].started}=true'],
                       check=True, timeout=320)

    def flow():
        helm(1, "install", party_values(1))
        subprocess.run([*scoped(1), "rollout", "status", "deployment/demo-keycloak", "--timeout=480s"],
                       check=True, timeout=500)
        keycloak = configmap(scoped(1), "demo-internal-trust")["keycloak.crt"]
        for index in PARTIES[1:]:
            helm(index, "install", party_values(index, keycloak))

        run_steps(prerequisite("peer-exposure")["steps"], {"cluster": "demo"}, kubectl, kubectl,
                  {"localPeers": [{"peer": "1", "peerNamespace": party(1)}]})
        print("Party 1 exposed its peer through LoadBalancers with the landing's commands", flush=True)

        identities = {}
        for index in PARTIES:
            name = f"demo-{index}-identity"
            identities[index] = wait_for(f"party {index} to publish its peer certificate",
                                         lambda: published(scoped(index), name), timeout=180)
        print("Every party published its peer certificate", flush=True)

        for index in PARTIES:
            helm(index, "upgrade", party_values(index, None if index == 1 else keycloak, identities))
        for index in PARTIES:
            replace_peer(index)
            subprocess.run([*scoped(index), "rollout", "status", "deployment/demo-hub", "--timeout=480s"],
                           check=True, timeout=500)
            test = subprocess.run(["helm", "--kubeconfig", str(kubeconfig), "-n", party(index), "test", "wizard",
                                   "--logs", "--timeout", "180s"], check=True, timeout=240, capture_output=True,
                                  text=True)
            print(test.stdout, flush=True)
            if "outdated pod template" in test.stdout:
                raise RuntimeError(f"party {index} peer still runs the template from before the exchange")
        print("Peers accepted the exchanged certificates and every party passed helm test", flush=True)

        trust = configmap(scoped(1), "demo-internal-trust")["ca.pem"]
        credentials, shares = initialize(scoped(1), len(PARTIES), sso=SSO, trust=trust)
        print("Party 1 Hub initialized all peers and signed", flush=True)
        for index in PARTIES[1:]:
            hub_session(scoped(index), trust=trust, sso=SSO, count=len(PARTIES), credentials=credentials)
        print("Parties 2 and 3 signed through their own Hubs", flush=True)

        replace_peer(2)
        hub_session(scoped(2), trust=trust, sso=SSO, count=len(PARTIES), credentials=credentials,
                    unseal={"2": shares["2"]})
        hub_session(scoped(3), trust=trust, sso=SSO, count=len(PARTIES), credentials=credentials)
        print("Party 2 unsealed its restarted peer and party 3 signed with it", flush=True)

    run_with_diagnostics(flow, [(party(index), f"demo-{index}") for index in PARTIES])
