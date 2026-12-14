import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import acme
from edge import (applies, chart_values, check_edge, edge_address, install_cert_manager, install_gateway, operation,
                  own_certificate_steps, platform_steps, run_steps)
from federation import deploy_federation
from maintenance import unlock, wait_for


ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts" / "tkeeper"
EVALUATION = CHART / "examples" / "evaluation.yaml"
CLUSTER = "wizard"
NAMESPACE = "wizard-smoke"
GKE_CLUSTERS = "/container/v1/projects/floci-local/locations/us-central1/clusters"
AKS_CLUSTERS = "/subscriptions/wizard/resourceGroups/wizard/providers/Microsoft.ContainerService/managedClusters"
AKS_VERSION = "?api-version=2024-04-01"
OCI_TENANCY = "ocid1.tenancy.oc1..flocilocaltenancy0000000000000000000000000000000000000000"
OCI_CLUSTERS = "/20180222/clusters"
K3S_VERSION = "1.37.2"
K3S_IMAGE = f"rancher/k3s:v{K3S_VERSION}-k3s1"
NODE_IMAGE_KEYS = {
    "eks": "FLOCI_SERVICES_EKS_DEFAULT_IMAGE",
    "gke": "FLOCI_GCP_SERVICES_GKE_DEFAULT_IMAGE",
    "aks": "FLOCI_AZ_SERVICES_AKS_DEFAULT_IMAGE",
    "oke": "FLOCI_OCI_SERVICES_OKE_DEFAULT_IMAGE",
}

EMULATORS = {
    "eks": (
        "floci/floci:2.6.0@sha256:8e4febf54c41f18b68d7970e81143fea68ed5f50c54688fae0f23a122587a7b5",
        4566, "aws", "FLOCI_STORAGE_MODE", "FLOCI_SERVICES_EKS_DOCKER_NETWORK",
        "FLOCI_SERVICES_EKS_MOCK=false", "FLOCI_SERVICES_EKS_DEFAULT_STORAGE_CLASS=true",
    ),
    "gke": (
        "floci/floci-gcp:0.14.0@sha256:30ebee6fd89537e7be300a2d0111549c6c8a8bae5a3284ec95397db700d1f760",
        4588, "gcp", "FLOCI_GCP_STORAGE_MODE", "FLOCI_GCP_SERVICES_GKE_DOCKER_NETWORK",
        "FLOCI_GCP_SERVICES_GKE_MOCK=false",
    ),
    "aks": (
        "floci/floci-az:0.18.0@sha256:2fd1b14fb921e5039c81cb4faa1ae6d8c2cb4610c32ac1defc5f3cee8a394cfe",
        4577, "az", "FLOCI_AZ_STORAGE_MODE", "FLOCI_AZ_SERVICES_DOCKER_NETWORK",
        "FLOCI_AZ_SERVICES_AKS_MOCKED=false",
    ),
    "oke": (
        "floci/floci-oci:0.8.0@sha256:1f2905df3e1ee41e7c629006ea3a44be4ca952e853d14e72e5c207423c341619",
        4599, "oci", "FLOCI_OCI_STORAGE_MODE", "FLOCI_OCI_SERVICES_DOCKER_NETWORK",
        "FLOCI_OCI_SERVICES_OKE_MOCK=false",
    ),
}


def command(*args, capture=True, timeout=360):
    if capture:
        return subprocess.check_output(args, text=True, timeout=timeout).strip()
    subprocess.run(args, check=True, timeout=timeout)


def request(endpoint, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    call = urllib.request.Request(
        endpoint + path, data=data, method=method, headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(call, timeout=120) as response:
            return response.headers, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"{method} {path}: HTTP {error.code} {error.read().decode(errors='replace')}") from error


def state(value, expected):
    if str(value).upper() in {"FAILED", "CANCELED", "ERROR", "DEGRADED"}:
        raise RuntimeError(f"Cluster reported {value}")
    return value == expected


def provision_eks(api, name):
    api("POST", "/clusters", {
        "name": name, "roleArn": "arn:aws:iam::000000000000:role/wizard",
        "resourcesVpcConfig": {"subnetIds": []},
    })
    wait_for("EKS ACTIVE", lambda: state(api("GET", f"/clusters/{name}")[1]["cluster"]["status"], "ACTIVE"))


def provision_gke(api, name):
    api("POST", GKE_CLUSTERS, {"cluster": {"name": name}})
    wait_for("GKE RUNNING", lambda: state(api("GET", f"{GKE_CLUSTERS}/{name}")[1]["status"], "RUNNING"))


def provision_aks(api, name):
    path = f"{AKS_CLUSTERS}/{name}{AKS_VERSION}"
    api("PUT", path, {
        "location": "eastus",
        "properties": {
            "dnsPrefix": name,
            "agentPoolProfiles": [{"name": "workers", "count": 1, "vmSize": "Standard_DS2_v2", "mode": "System"}],
        },
    })
    wait_for("AKS Succeeded", lambda: state(api("GET", path)[1]["properties"]["provisioningState"], "Succeeded"))


def provision_oke(api, name):
    _, vcn = api("POST", "/20160918/vcns", {
        "compartmentId": OCI_TENANCY, "cidrBlocks": ["10.0.0.0/16"], "displayName": name,
    })
    headers, _ = api("POST", OCI_CLUSTERS, {
        "compartmentId": OCI_TENANCY, "kubernetesVersion": f"v{K3S_VERSION}", "name": name, "vcnId": vcn["id"],
    })
    work = f"/20180222/workRequests/{headers['opc-work-request-id']}"
    wait_for("OKE work request", lambda: state(api("GET", work)[1]["status"], "SUCCEEDED"))
    cluster_id = api("GET", work)[1]["resources"][0]["identifier"]
    if api("GET", f"{OCI_CLUSTERS}/{cluster_id}")[1]["lifecycleState"] != "ACTIVE":
        raise RuntimeError("OKE cluster is not ACTIVE")


PROVISION = {"eks": provision_eks, "gke": provision_gke, "aks": provision_aks, "oke": provision_oke}


def host_port(docker, container, port):
    bindings = command(*docker, "port", container, f"{port}/tcp")
    return int(bindings.splitlines()[0].rsplit(":", 1)[1])


def emulator_ready(api, cloud):
    try:
        _, health = api("GET", "/_floci/health")
    except OSError:
        return False
    return health.get("cloud") == cloud and health.get("status") == "UP"


def cluster_container(docker, network, emulator):
    names = command(*docker, "ps", "--filter", f"network={network}", "--format", "{{.Names}}").splitlines()
    nodes = [name for name in names if name != emulator and re.search(r"-(eks|gke|aks|oke)-", name)]
    if len(nodes) > 1:
        raise RuntimeError(f"Expected one Kubernetes control-plane container, got {len(nodes)}")
    return nodes[0] if nodes else None


def worker_ready(docker, node):
    return ready_nodes(docker, node) > 0


SELF_MANAGED = "self-managed"
EDGE_ZONE = "wizard.test"
EDGE_HOSTS = {"hub": "hub." + EDGE_ZONE, "sso": "sso." + EDGE_ZONE}
CERTIFICATE = ("gateway-system", "demo-public", "public-tls")
POOL_LABEL = "tkeeper.org/pool=keeper"
POOL_TAINT = "tkeeper.org/dedicated=true:NoSchedule"


def add_workers(docker, network, server, count, labeled=True):
    """Joins keeper-pool agents to the cluster. labeled: tainted and zoned at join, as a cloud node pool does."""
    node = json.loads(command(*docker, "exec", server, "kubectl", "get", "nodes", "-o", "json"))["items"][0]
    address = next(a["address"] for a in node["status"]["addresses"] if a["type"] == "InternalIP")
    attached = json.loads(command(*docker, "inspect", server, "--format", "{{json .NetworkSettings.Networks}}"))
    lan = next(name for name, settings in attached.items() if settings["IPAddress"] == address)
    image = command(*docker, "inspect", server, "--format", "{{.Config.Image}}")
    token = command(*docker, "exec", server, "cat", "/var/lib/rancher/k3s/server/node-token")
    with tempfile.NamedTemporaryFile("w") as join:
        join.write(f"K3S_URL=https://{address}:6443\nK3S_TOKEN={token}\n")
        join.flush()
        for zone in range(1, count + 1):
            pool = [f"--node-label={POOL_LABEL}", f"--node-label=topology.kubernetes.io/zone=zone-{zone}",
                    f"--node-taint={POOL_TAINT}"] if labeled else []
            command(*docker, "run", "-d", "--privileged", "--name", f"{network}-worker-{zone}", "--network", lan,
                    "--tmpfs", "/run", "--tmpfs", "/var/run", "--env-file", join.name, image, "agent", *pool)
    wait_for(f"{count} keeper pool workers", lambda: ready_nodes(docker, server) == count + 1, timeout=180)


def ready_nodes(docker, node):
    nodes = json.loads(command(*docker, "exec", node, "kubectl", "get", "nodes", "-o", "json"))
    return sum(
        condition["type"] == "Ready" and condition["status"] == "True"
        for item in nodes["items"] for condition in item.get("status", {}).get("conditions", [])
    )


def load_images(docker, node, images):
    with tempfile.TemporaryFile() as archive:
        subprocess.run((*docker, "image", "save", *images), stdout=archive, check=True, timeout=360)
        archive.seek(0)
        subprocess.run(
            (*docker, "exec", "-i", node, "ctr", "--namespace", "k8s.io", "images", "import", "--digests", "-"),
            stdin=archive, stdout=subprocess.DEVNULL, check=True, timeout=360,
        )


def scoped(kubectl, namespace):
    return (*kubectl[:-1], namespace)


def get(kubectl, namespace, resource):
    return json.loads(command(*scoped(kubectl, namespace), "get", resource, "-o", "json"))


def bound_claims(kubectl, peers):
    claims = {}
    for name, namespace in {**peers, "demo-postgres": NAMESPACE}.items():
        claim = get(kubectl, namespace, "pvc/data-" + name + "-0")
        if claim["status"]["phase"] != "Bound" or claim["metadata"].get("deletionTimestamp"):
            raise RuntimeError(f"{name} lost its bound volume")
        claims[name] = (claim["metadata"]["uid"], claim["spec"]["volumeName"])
    return claims


def live_state(kubectl, peers):
    pins, containers = {}, {}
    for peer, namespace in peers.items():
        identity = get(kubectl, namespace, "configmap/" + peer + "-identity")
        pins[peer] = identity["data"]["spki-sha256"]
        pod = get(kubectl, namespace, "pod/" + peer + "-0")
        status = pod["status"]["containerStatuses"][0]
        if not status["ready"] or status["restartCount"]:
            raise RuntimeError(f"{peer} is sealed or has restarted")
        containers[peer] = (pod["metadata"]["uid"], status["containerID"])
    return bound_claims(kubectl, peers), pins, containers


def wait_peers(kubectl, peers, ready=False):
    selector = 'jsonpath={.status.containerStatuses[?(@.name=="keeper")].started}=true'
    for peer, namespace in peers.items():
        command(*scoped(kubectl, namespace), "wait", "pod/" + peer + "-0", "--timeout=300s",
                "--for=condition=Ready" if ready else "--for=" + selector, capture=False)


def check_eviction(kubectl, namespace):
    url = f"/api/v1/namespaces/{namespace}/pods/demo-1-0/eviction?dryRun=All"
    eviction = {"apiVersion": "policy/v1", "kind": "Eviction", "metadata": {"name": "demo-1-0", "namespace": namespace}}
    result = subprocess.run([*kubectl, "create", "--raw", url, "-f", "-"], input=json.dumps(eviction),
                            text=True, capture_output=True, timeout=30)
    if not result.returncode or "disruption budget" not in result.stderr.lower():
        raise RuntimeError(f"expected the budget to block eviction: {result.stderr}")


def maintenance(helm, kubectl, values, peers):
    unseal_first = unlock(kubectl, len(peers))
    wait_peers(kubectl, peers, ready=True)
    before = live_state(kubectl, peers)
    check_eviction(kubectl, peers["demo-1"])
    upgrade = (*helm, "upgrade", CLUSTER, str(CHART), *values, "--hide-notes")
    rejected = subprocess.run([*upgrade, "--set", "cluster.name=other"], capture_output=True, text=True)
    if not rejected.returncode or "planned migration" not in rejected.stderr:
        raise RuntimeError(f"unsafe upgrade was not rejected as expected: {rejected.stderr}")

    command(*upgrade, capture=False)
    command(*upgrade, "--set-string", "podAnnotations.maintenance=planned", capture=False)
    if live_state(kubectl, peers) != before:
        raise RuntimeError("upgrade replaced a running peer, its identity or its storage")
    print("Both upgrades preserved live, unsealed Keepers", flush=True)

    first = {"demo-1": peers["demo-1"]}
    client = scoped(kubectl, first["demo-1"])
    command(*client, "delete", "pod/demo-1-0", "--wait=true", capture=False)
    wait_for("replacement pod", lambda: command(*client, "get", "pod/demo-1-0", "--ignore-not-found", "-o", "name"))
    wait_peers(kubectl, first)
    unseal_first()
    wait_peers(kubectl, first, ready=True)
    after = live_state(kubectl, peers)
    changed = {peer for peer in peers if before[2][peer] != after[2][peer]}
    if before[:2] != after[:2] or changed != {"demo-1"}:
        raise RuntimeError("planned restart did not preserve the original claims, identities and unaffected peers")
    print("Replacement Keeper accepted the original shares and signed with the original key", flush=True)

    command(*helm, "uninstall", CLUSTER, "--wait", capture=False)
    if bound_claims(kubectl, peers) != before[0]:
        raise RuntimeError("uninstall changed data claims")
    reinstall = subprocess.run([*helm, "install", CLUSTER, str(CHART), *values, "--dry-run=server"],
                               capture_output=True, text=True, timeout=60)
    if not reinstall.returncode or "existing claim" not in reinstall.stderr:
        raise RuntimeError(f"reinstall failed to protect existing data: {reinstall.stderr}")
    print("Uninstall retained all claims and reinstall refused to reuse them", flush=True)


EXCLUDED_CAPACITY = {
    "eks": "eks.amazonaws.com/compute-type=auto",
    "gke": "cloud.google.com/gke-provisioning=spot",
    "aks": "kubernetes.azure.com/priority=spot",
    "oke": "oci.oraclecloud.com/oke-is-preemptible=true",
}


def check_unschedulable(kubectl, count):
    peers = json.loads(command(*kubectl[:-2], "get", "pods", "-A", "-l", "tkeeper.org/peer", "-o", "json"))["items"]
    for peer in peers:
        if peer["spec"].get("nodeName"):
            raise RuntimeError("Keeper scheduled on replaceable capacity")
        conditions = peer["status"].get("conditions", [])
        if not any(c.get("reason") == "Unschedulable" and "affinity" in c.get("message", "").lower()
                   for c in conditions):
            return False
    return len(peers) == count


def create_retained_class(kubectl):
    storage = {"apiVersion": "storage.k8s.io/v1", "kind": "StorageClass", "metadata": {"name": "test-retain"},
               "provisioner": "rancher.io/local-path", "volumeBindingMode": "WaitForFirstConsumer",
               "reclaimPolicy": "Retain"}
    subprocess.run([*kubectl, "create", "-f", "-"], text=True, input=json.dumps(storage), check=True)


def report_cluster(cluster):
    """Pod states, node pressure and taints, and recent warnings, printed when a deployment step fails."""
    pressure = ('custom-columns=NODE:.metadata.name,'
                'CONDITIONS:.status.conditions[?(@.status=="True")].type,TAINTS:.spec.taints[*].key')
    for args in (("get", "pods,jobs,pvc", "-A"), ("get", "nodes", "-o", pressure),
                 ("get", "events", "-A", "--field-selector", "type=Warning", "--sort-by=.lastTimestamp")):
        subprocess.run((*cluster, *args), check=False, timeout=30)


def deploy(docker, node, kubeconfig, args, platform):
    if args.load_image:
        load_images(docker, node, args.load_image)

    helm = ("helm", "--kubeconfig", str(kubeconfig), "-n", NAMESPACE)
    kubectl = (*docker, "exec", "-i", node, "kubectl", "-n", NAMESPACE)
    if args.federation:
        create_retained_class(kubectl)
        values = ["-f", str(EVALUATION), "--set-string", "resources.requests.cpu=250m,resources.limits.cpu=1,"
                  "resources.requests.memory=640Mi,resources.limits.memory=640Mi",
                  "--set", f"edition={args.edition or 'digital-assets'},storage.className=test-retain"]

        def diagnose(flow, peers):
            try:
                flow()
            except (RuntimeError, subprocess.SubprocessError, TimeoutError):
                report_cluster(kubectl[:-2])
                for namespace, peer in peers:
                    for container in ("identity", "keeper"):
                        subprocess.run((*scoped(kubectl, namespace), "logs", peer + "-0", "-c", container,
                                        "--tail=25"), check=False, timeout=15)
                raise

        deploy_federation(kubectl[:-2], kubeconfig, CHART, values, diagnose)
        return
    split = platform == "gke" and not args.solo
    peers = {f"demo-{i}": f"peer-{i}" if split else NAMESPACE for i in range(1, 2 if args.solo else 4)}
    values = ["-f", str(EVALUATION), "--set-string", "resources.requests.cpu=250m,resources.limits.cpu=1,"
              "resources.requests.memory=640Mi,resources.limits.memory=640Mi"]
    if args.hardened:
        values += ["--set", "evaluation=false,scheduling.nodeSpread=required,scheduling.zoneSpread=required,"
                   "priorityClass.create=true,hub.replicas=2,"
                   f"hub.host={EDGE_HOSTS['hub']},keycloak.host={EDGE_HOSTS['sso']}",
                   "--set-string", "resources.requests.cpu=1", *chart_values("keeper-nodes"), *chart_values("gateway")]
    if args.values:
        values += ["-f", str(args.values)]
    if args.edition:
        values += ["--set", f"edition={args.edition}"]
    if args.solo:
        values += ["--set", "setup=solo"]
    if split:
        members = [{"id": i, "namespace": ns} for i, ns in enumerate(peers.values(), 1)]
        values += ["--set", "createNamespaces=true", "--set-json", "cluster.peers=" + json.dumps(members)]
    values += ["--set", "cluster.name=demo,authority.arbitrary=true,disruption.blockEviction=true,disruption.doNotDisrupt=true"]
    if platform == SELF_MANAGED:
        workers = command(*kubectl, "get", "nodes", "-l", "!node-role.kubernetes.io/control-plane", "-o",
                          "jsonpath={.items[*].metadata.name}").split()
        machines = [{"node": name, "zone": f"room-{index}"} for index, name in enumerate(workers, 1)]
        steps = platform_steps("keeper-nodes", platform) + platform_steps("storage", platform)
        run_steps(steps, {"provisioner": "rancher.io/local-path"}, helm[:-2], kubectl[:-2], {"keeperNodes": machines})
        values += chart_values("storage", platform)
        print("Machines and storage prepared with the self-managed steps", flush=True)
    else:
        create_retained_class(kubectl)
        values += ["--set", "storage.className=test-retain"]
    tools = command("helm", "show", "values", str(CHART), "--jsonpath",
                    "{.toolsImage.repository}:{.toolsImage.tag}@{.toolsImage.digest}")
    certificate = "own" if args.own_certificate else "letsencrypt"
    exposure = "internet" if platform == SELF_MANAGED else "internal"
    answers = {"certificate": certificate, "exposure": exposure}
    own = server = None
    if args.hardened:
        own = install_gateway(docker, node, helm[:-2], kubectl[:-2], list(EDGE_HOSTS.values()), exposure, platform,
                              certificate)
        print(f"Envoy Gateway installed from the landing's steps for certificate {certificate}", flush=True)
        if certificate == "letsencrypt":
            server = acme.start(kubectl[:-2], tools, EDGE_ZONE, list(EDGE_HOSTS.values()), edge_address(kubectl[:-2]))
            values += install_cert_manager(helm[:-2], kubectl[:-2], exposure, "rfc2136", server)
            values += ["--set", "edge.tls.letsencrypt.server=" + server["server"],
                       "--set-json", "edge.tls.letsencrypt.caBundle=" + json.dumps(server["caBundle"])]
        else:
            values += ["--set", "edge.tls.mode=own"]
    capacity = EXCLUDED_CAPACITY.get(platform)
    if capacity:
        command(*kubectl, "label", "nodes", "--all", capacity, "--overwrite")
    command(*helm, "install", CLUSTER, str(CHART), "--create-namespace", "--hide-notes", *values, capture=False)
    try:
        if capacity:
            wait_for("Keeper to reject " + capacity, lambda: check_unschedulable(kubectl, len(peers)), timeout=90)
            command(*kubectl, "label", "nodes", "--all", capacity.split("=")[0] + "-")
            print("Scheduler excluded " + capacity, flush=True)
        for component in ("keycloak", "hub"):
            command(*kubectl, "rollout", "status", f"deployment/demo-{component}", "--timeout=480s",
                    capture=False, timeout=500)
        if args.hardened:
            check_certificates(docker, node, helm, kubectl, tools, answers, own, server)
        wait_peers(kubectl, peers)
        command(*helm, "test", CLUSTER, "--logs", "--timeout", "180s", capture=False)
        maintenance(helm, kubectl, values, peers)
    except (RuntimeError, subprocess.SubprocessError, TimeoutError):
        report_cluster(kubectl[:-2])
        for peer, namespace in peers.items():
            subprocess.run((*scoped(kubectl, namespace), "logs", peer + "-0", "-c", "keeper", "--tail=25"), check=False, timeout=15)
        raise


def check_certificates(docker, node, helm, kubectl, tools, answers, own, server):
    """HTTPS through the Gateway with the certificate the customer chose, then with its replacement: renewed by
    cert-manager, or swapped in by the customer with the replace-certificate steps."""
    cluster = kubectl[:-2]
    namespace, name, secret = CERTIFICATE
    hosts = (EDGE_HOSTS["hub"], EDGE_HOSTS["sso"])
    if server:
        waits = [step for step in operation("install")["steps"] if step.get("when") and applies(step, answers)]
        if not waits:
            raise RuntimeError("the install steps do not wait for the certificate")
        run_steps(waits, {"cluster": "demo"}, helm[:-2], cluster, answers=answers)
        print("cert-manager got the certificate from Pebble", flush=True)
        authority = acme.root(cluster, tools, server)
        first = acme.served(cluster, namespace, secret)
        check_edge(cluster, NAMESPACE, tools, authority, *hosts, leaf=first)
        renewed = acme.wait_renewal(cluster, namespace, name, secret, first)
        wait_for("Envoy to serve the renewed certificate", lambda: edge_serves(cluster, tools, authority, hosts, renewed),
                 timeout=120)
        print("Envoy serves the renewed certificate without a restart", flush=True)
        return
    check_edge(cluster, NAMESPACE, tools, own, *hosts, leaf=acme.served(cluster, namespace, secret))
    replacement = operation("replace-certificate")
    new = own_certificate_steps(docker, node, helm[:-2], cluster, list(EDGE_HOSTS.values()), replacement["steps"],
                                answers=answers)
    leaf = acme.served(cluster, namespace, secret)
    wait_for("Envoy to serve the replaced certificate", lambda: edge_serves(cluster, tools, new, hosts, leaf), timeout=120)
    print("Envoy serves the replaced certificate without a restart", flush=True)


def edge_serves(kubectl, tools, authority, hosts, leaf):
    try:
        check_edge(kubectl, NAMESPACE, tools, authority, *hosts, leaf=leaf)
    except subprocess.CalledProcessError:
        return False
    return True


def cleanup(docker, network, api):
    try:
        if api:
            api("POST", "/_floci/state/reset")
    except OSError as error:
        print(f"Floci stopped responding during cleanup: {error}", file=sys.stderr)
    finally:
        containers = command(*docker, "ps", "-aq", "--filter", f"network={network}").splitlines()
        containers += command(*docker, "ps", "-aq", "--filter", f"name={network}-worker-").splitlines()
        if containers:
            command(*docker, "rm", "-fv", *set(containers))
        command(*docker, "network", "rm", network)
        volumes = command(*docker, "volume", "ls", "-q", "--filter", f"name={network}").splitlines()
        for volume in volumes:
            if volume.endswith("-" + network):
                command(*docker, "volume", "rm", volume)


def run_self_managed(docker, args):
    """Kubernetes the customer installed on their own machines: plain k3s, no cloud API."""
    network = f"wizard-floci-{uuid.uuid4().hex[:12]}"
    server = f"{network}-server"
    command(*docker, "network", "create", network)
    try:
        command(*docker, "run", "-d", "--privileged", "--name", server, "--network", network, "--tmpfs", "/run",
                "--tmpfs", "/var/run", "-p", "127.0.0.1::6443", K3S_IMAGE, "server",
                "--disable=traefik,gateway-api-crd", "--tls-san=127.0.0.1")
        wait_for("self-managed control plane", lambda: subprocess.run(
            [*docker, "exec", server, "kubectl", "get", "nodes"], capture_output=True).returncode == 0
            and worker_ready(docker, server), timeout=180)
        add_workers(docker, network, server, 1 if args.solo else 3, labeled=False)
        config = command(*docker, "exec", server, "cat", "/etc/rancher/k3s/k3s.yaml")
        config = config.replace("https://127.0.0.1:6443", f"https://127.0.0.1:{host_port(docker, server, 6443)}")
        with tempfile.TemporaryDirectory(prefix="wizard-floci-") as directory:
            kubeconfig = Path(directory) / "kubeconfig"
            kubeconfig.touch(mode=0o600)
            kubeconfig.write_text(config)
            print("self-managed: plain k3s with three unlabelled machines", flush=True)
            deploy(docker, server, kubeconfig, args, SELF_MANAGED)
    finally:
        cleanup(docker, network, None)


def node_image(docker, platform, args):
    if args.cluster_only or (platform != "oke" and not args.hardened):
        return K3S_IMAGE
    target = "oke" if platform == "oke" else "gateway"
    image = f"tkeeper-wizard-{target}-k3s:{K3S_VERSION}"
    fixture = ROOT / "tests" / "floci"
    command(*docker, "build", "--build-arg", f"K3S_IMAGE={K3S_IMAGE}", "--target", target, "-t", image,
            "-f", str(fixture / "k3s.Dockerfile"), str(fixture), capture=False)
    return image


def run(docker, platform, args):
    if platform == SELF_MANAGED:
        return run_self_managed(docker, args)
    image, port, cloud, storage, network_key, *settings = EMULATORS[platform]
    settings.append(f"{NODE_IMAGE_KEYS[platform]}={node_image(docker, platform, args)}")

    network = f"wizard-floci-{uuid.uuid4().hex[:12]}"
    emulator = f"{network}-emulator"
    api = None
    command(*docker, "network", "create", network)
    try:
        command(*docker, "run", "-d", "--name", emulator, "--network", network,
                "--mount", "type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock",
                "-p", f"127.0.0.1::{port}", "-e", f"{storage}=memory",
                "-e", f"{network_key}={network}", *(f"--env={value}" for value in settings), image)
        endpoint = f"http://127.0.0.1:{host_port(docker, emulator, port)}"

        def api(method, path, body=None):
            return request(endpoint, method, path, body)

        wait_for(f"{platform} emulator", lambda: emulator_ready(api, cloud), timeout=60)
        PROVISION[platform](api, network)
        node = wait_for(f"{platform} k3s container", lambda: cluster_container(docker, network, emulator), timeout=30)
        wait_for(f"{platform} Kubernetes worker", lambda: worker_ready(docker, node), timeout=120)
        if args.hardened:
            add_workers(docker, network, node, 1 if args.solo else 3)
        kubernetes_port = host_port(docker, node, 6443)
        config = command(*docker, "exec", node, "cat", "/etc/rancher/k3s/k3s.yaml")
        config = config.replace("https://127.0.0.1:6443", f"https://127.0.0.1:{kubernetes_port}")
        with tempfile.TemporaryDirectory(prefix="wizard-floci-") as directory:
            kubeconfig = Path(directory) / "kubeconfig"
            kubeconfig.touch(mode=0o600)
            kubeconfig.write_text(config)
            command("helm", "--kubeconfig", str(kubeconfig), "list")
            print(f"{platform}: Floci created a live Kubernetes API", flush=True)
            if not args.cluster_only:
                deploy(docker, node, kubeconfig, args, platform)
    finally:
        cleanup(docker, network, api)


def main():
    parser = argparse.ArgumentParser(description="Provision disposable Floci Kubernetes clusters and test Wizard.")
    parser.add_argument("platform", choices=[*EMULATORS, SELF_MANAGED, "all"])
    parser.add_argument("--docker-context", required=True, help="Local Docker context on a disposable VM or CI runner")
    parser.add_argument("--edition", choices=["ai", "digital-assets", "agentic-finance", "pki"])
    parser.add_argument("--solo", action="store_true")
    parser.add_argument("--federation", action="store_true",
                        help="Three parties, one release and one peer each, exchanging certificates")
    parser.add_argument("--hardened", action="store_true",
                        help="Turn evaluation off: tainted keeper pool, one peer per node and zone, public hosts")
    parser.add_argument("--own-certificate", action="store_true",
                        help="With --hardened: the customer brings the certificate instead of cert-manager")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cluster-only", action="store_true", help="Check cluster creation and Helm API access")
    mode.add_argument("--values", type=Path, help="Overlay with pullable Keeper, Hub and Keycloak images")
    parser.add_argument("--load-image", action="append", default=[], metavar="IMAGE", help="Import a local test image")
    args = parser.parse_args()
    if args.values and not args.values.is_file():
        parser.error(f"Values file does not exist: {args.values}")
    if args.federation and (args.solo or args.hardened):
        parser.error("--federation runs three evaluation parties: combine it with neither --solo nor --hardened")
    if args.own_certificate and not args.hardened:
        parser.error("--own-certificate needs --hardened")
    if args.platform == SELF_MANAGED and not args.hardened:
        parser.error("self-managed tests the steps for own servers: add --hardened")
    if args.cluster_only and (args.load_image or args.hardened or args.federation):
        parser.error("--load-image, --hardened and --federation require a deployment")

    docker = ("docker", "--context", args.docker_context)
    platforms = EMULATORS if args.platform == "all" else (args.platform,)
    failures = []
    for platform in platforms:
        try:
            run(docker, platform, args)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{platform}: {error}", file=sys.stderr)
            failures.append(platform)
    if failures:
        sys.exit(f"Failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
