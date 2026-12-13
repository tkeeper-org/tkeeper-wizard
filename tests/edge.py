"""Runs the setup steps the landing shows, exactly as operations.json lists them, then sends HTTPS through the edge."""

import json
import re
import shlex
import subprocess
import tempfile
from pathlib import Path

from maintenance import wait_for


CONTRACT = Path(__file__).resolve().parents[1] / "charts" / "tkeeper" / "operations.json"
PLACEHOLDER = re.compile(r"\{([A-Za-z]+)\}")
K3S_GATEWAY_API = "/var/lib/rancher/k3s/server/manifests/gateway-api-crd.yaml"

CHECK = r'''
import http.client, json, os, socket, ssl, sys
address = sys.argv[1]
context = ssl.create_default_context(cadata=os.environ["EDGE_CA"])

class Edge(http.client.HTTPSConnection):
    def connect(self):
        self.sock = context.wrap_socket(socket.create_connection((address, 443), 20), server_hostname=self.host)

def get(host, path):
    connection = Edge(host, 443, timeout=20)
    connection.request("GET", path)
    response = connection.getresponse()
    return response.status, response.read()

failures = []
def expect(label, ok, detail):
    print(("ok   " if ok else "FAIL ") + label + ": " + detail)
    if not ok:
        failures.append(label)

status, _ = get(os.environ["HUB"], "/")
expect("Hub web app", status == 200, str(status))
status, body = get(os.environ["HUB"], "/auth/config")
expect("Hub sign-in config", status == 200 and body.startswith(b"{"), str(status))
status, _ = get(os.environ["HUB"], "/v1/system/peers")
expect("Hub REST API requires a token", status == 401, str(status))
status, _ = get(os.environ["HUB"], "/mcp")
expect("Hub MCP reaches the backend", status in (401, 405, 406), str(status))
status, body = get(os.environ["SSO"], "/realms/tkeeper/.well-known/openid-configuration")
issuer = json.loads(body).get("issuer") if status == 200 else None
expect("Keycloak sign-in", issuer == "https://" + os.environ["SSO"] + "/realms/tkeeper", "%s %s" % (status, issuer))
status, _ = get(os.environ["SSO"], "/admin/")
expect("Keycloak admin console stays private", status == 404, str(status))
sys.exit(1 if failures else 0)
'''


def prerequisite(name):
    return next(p for p in json.loads(CONTRACT.read_text())["prerequisites"] if p["id"] == name)


def fill(text, placeholders):
    return PLACEHOLDER.sub(lambda m: placeholders.get(m.group(1), m.group(0)), text)


def run_steps(steps, placeholders, helm, kubectl, each=None):
    """helm runs on this machine, kubectl inside the cluster node: both with the same arguments the landing shows.
    A step with "each" runs once per entry of each[name], with that entry's placeholders."""
    for step in steps:
        if "each" in step:
            for item in each[step["each"]]:
                run_steps([{k: v for k, v in step.items() if k != "each"}], {**placeholders, **item}, helm, kubectl)
            continue

        def tool(command):
            argv = shlex.split(fill(command, placeholders))
            return [*{"helm": helm, "kubectl": kubectl}[argv[0]], *argv[1:]]

        if "apply" in step:
            subprocess.run([*kubectl, "apply", "-f", "-"], input=fill(step["apply"], placeholders), text=True,
                           check=True, timeout=120)
            continue
        output = subprocess.run(tool(step["run"]), check=True, timeout=600, capture_output=True, text=True).stdout
        if "pipe" in step:
            subprocess.run(tool(step["pipe"]), input=output, text=True, check=True, timeout=300,
                           stdout=subprocess.DEVNULL)


def chart_values(name, platform=None):
    """--set-json arguments for the values a prerequisite asks for, on every platform or on this one."""
    entry = prerequisite(name)
    values = {**entry.get("values", {}), **entry.get("platforms", {}).get(platform, {}).get("values", {})}
    return [argument for key, value in values.items() for argument in ("--set-json", f"{key}={json.dumps(value)}")]


def platform_steps(name, platform):
    return prerequisite(name)["platforms"][platform].get("steps", [])


def remove_bundled_gateway_api(docker, node, kubectl):
    """k3s ships Gateway API CRDs. Managed clusters do not, so the test starts without them."""
    subprocess.run([*docker, "exec", node, "rm", "-f", K3S_GATEWAY_API], check=True)
    wait_for("k3s Gateway API chart", lambda: subprocess.run(
        [*kubectl, "-n", "kube-system", "get", "helmchart", "gateway-api-crd"], capture_output=True).returncode == 0,
        timeout=180)
    subprocess.run([*kubectl, "-n", "kube-system", "delete", "helmchart", "gateway-api-crd", "--wait=true"],
                   check=True, timeout=180)
    kinds = "crd,validatingadmissionpolicy,validatingadmissionpolicybinding"
    names = subprocess.run([*kubectl, "get", kinds, "-o", "name"], capture_output=True, text=True, check=True).stdout
    gateway = [name for name in names.split() if "gateway.networking.k8s.io" in name.split("/", 1)[1]]
    if gateway:
        subprocess.run([*kubectl, "delete", "--wait=false", *gateway], check=True, timeout=60)
    wait_for("Gateway API CRDs to go away", lambda: "gateway.networking.k8s.io" not in subprocess.run(
        [*kubectl, "get", "crd", "-o", "name"], capture_output=True, text=True, check=True).stdout, timeout=180)


ENVOY_SERVICE = ("gateway.envoyproxy.io/owning-gateway-name=public,"
                 "gateway.envoyproxy.io/owning-gateway-namespace=gateway-system")


def load_balancer_annotations(exposure, platform):
    return json.loads(CONTRACT.read_text())["exposures"][exposure]["loadBalancerAnnotations"].get(platform, {})


def install_gateway(docker, node, helm, kubectl, hosts, exposure, platform):
    remove_bundled_gateway_api(docker, node, kubectl)
    annotations = load_balancer_annotations(exposure, platform)
    with tempfile.TemporaryDirectory() as directory:
        key, cert = Path(directory) / "tls.key", Path(directory) / "tls.crt"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                        "-days", "1", "-subj", "/CN=" + hosts[0], "-keyout", str(key), "-out", str(cert),
                        "-addext", "subjectAltName=" + ",".join("DNS:" + host for host in hosts)],
                       check=True, capture_output=True)
        subprocess.run([*docker, "exec", node, "mkdir", "-p", "/tmp/edge"], check=True)
        for path in (key, cert):
            subprocess.run([*docker, "cp", str(path), f"{node}:/tmp/edge/{path.name}"], check=True,
                           capture_output=True)
        run_steps(prerequisite("gateway")["steps"], {"tlsCert": "/tmp/edge/tls.crt", "tlsKey": "/tmp/edge/tls.key",
                                                     "loadBalancerAnnotations": json.dumps(annotations)}, helm, kubectl)
        subprocess.run([*docker, "exec", node, "rm", "-rf", "/tmp/edge"], check=True)
        certificate = cert.read_text()
    service = json.loads(subprocess.run([*kubectl, "-n", "envoy-gateway-system", "get", "service", "-l", ENVOY_SERVICE,
                                         "-o", "json"], capture_output=True, text=True, check=True).stdout)["items"]
    present = service[0]["metadata"].get("annotations", {}) if service else {}
    if not service or not present.items() >= annotations.items():
        raise RuntimeError(f"Envoy's Service lacks the {exposure} annotations {annotations}: {present}")
    print(f"Envoy's Service carries the {exposure} entry annotations {annotations}", flush=True)
    return certificate


def routes_accepted(kubectl, namespace):
    routes = json.loads(subprocess.run([*kubectl, "-n", namespace, "get", "httproute", "-o", "json"],
                                       capture_output=True, text=True, check=True).stdout)["items"]
    def accepted(route):
        conditions = [c for parent in route.get("status", {}).get("parents", []) for c in parent["conditions"]]
        return {c["type"] for c in conditions if c["status"] == "True"} >= {"Accepted", "ResolvedRefs"}
    return bool(routes) and all(map(accepted, routes))


def check_edge(kubectl, namespace, image, certificate, hub, sso):
    address = subprocess.run([*kubectl, "-n", "envoy-gateway-system", "get", "service", "-l", ENVOY_SERVICE, "-o",
                              "jsonpath={.items[0].spec.clusterIP}"], capture_output=True, text=True,
                             check=True).stdout
    wait_for("Envoy Gateway to accept every route", lambda: routes_accepted(kubectl, namespace), timeout=180)
    subprocess.run([*kubectl, "-n", namespace, "run", "edge-check", "--rm", "-i", "--restart=Never", "--quiet",
                    "--image", image, "--env", "EDGE_CA=" + certificate, "--env", "HUB=" + hub, "--env", "SSO=" + sso,
                    "--", "python3", "-I", "-c", CHECK, address], check=True, timeout=180)
    print("Hub and Keycloak answered through Envoy Gateway over the backend TLS policies", flush=True)
