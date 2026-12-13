"""Runs the landing's cloud commands for the keeper machines with each cloud's official CLI against Floci,
then reads the stored node pool back and checks what a peer relies on: label, taint, on-demand capacity, zones.
Floci OKE does not keep initial node labels, so OKE is checked for size and placement only."""
import argparse
import io
import json
import shlex
import subprocess
import sys
import tarfile
import tempfile
import uuid
from pathlib import Path

from edge import fill, prerequisite
from floci_deploy import (AKS_CLUSTERS, AKS_VERSION, EMULATORS, GKE_CLUSTERS, OCI_CLUSTERS, OCI_TENANCY, PROVISION,
                          command, emulator_ready, host_port, request)
from maintenance import wait_for

CLI = {
    "eks": "amazon/aws-cli:2.43.7@sha256:7c55c4b0a46756763006bc78766dcbcbb30f1642f26a5ec73b31af255bff12bd",
    "gke": "gcr.io/google.com/cloudsdktool/google-cloud-cli:595.0.0-alpine@sha256:2468c00a6f56d66323315dd14d7e9345a576a2afcc0739dffdeabed66ec56161",
    "aks": "mcr.microsoft.com/azure-cli:2.94.1@sha256:32a819682322c5479caff119b47bf5d74ee2c745f779220b719046560c37903a",
    "oke": "ghcr.io/oracle/oci-cli:3.98.0@sha256:4e34755e9e7515190a359b1e2ed227748d762428588aa4a52dbb7dc816f4c0e6",
}
LABEL = {"tkeeper.org/pool": "keeper"}
TAINT = {"key": "tkeeper.org/dedicated", "value": "true"}
ZONES = {"eks": "", "gke": "us-central1-a,us-central1-b,us-central1-c", "aks": "1 2 3", "oke": ""}


def placeholders(platform, cluster):
    return {
        "kubernetesCluster": cluster, "nodes": "3", "region": {"eks": "us-east-1", "gke": "us-central1"}.get(platform, ""),
        "zones": ZONES[platform], "machineType": {"eks": "m7i.large", "gke": "n2-standard-4", "aks": "Standard_D4s_v5",
                                                   "oke": "VM.Standard.E5.Flex"}[platform],
        "nodeRole": "arn:aws:iam::000000000000:role/tkeeper-node", "ebsRole": "arn:aws:iam::000000000000:role/ebs",
        "subnets": "subnet-a subnet-b subnet-c", "resourceGroup": "wizard", "compartment": OCI_TENANCY,
        "kubernetesVersion": "v1.37.2", "nodeImage": "ocid1.image.oc1..tkeeper",
    }


def cli(docker, network, platform, emulator, mount):
    port = EMULATORS[platform][1]
    url = f"http://{emulator}:{port}"
    base = [*docker, "run", "--rm", "--network", network, "-v", f"{mount}:/floci:ro"]
    if platform == "eks":
        return [*base, "-e", "AWS_ACCESS_KEY_ID=test", "-e", "AWS_SECRET_ACCESS_KEY=test", "-e", "AWS_DEFAULT_REGION=us-east-1",
                "-e", f"AWS_ENDPOINT_URL={url}", "--entrypoint", "aws", CLI[platform]], []
    if platform == "gke":
        return [*base, "-e", f"CLOUDSDK_API_ENDPOINT_OVERRIDES_CONTAINER={url}/container/",
                "-e", f"CLOUDSDK_API_ENDPOINT_OVERRIDES_SERVICEUSAGE={url}/",
                "-e", "CLOUDSDK_CORE_SHOULD_PROMPT_TO_ENABLE_API=false", "-e", "CLOUDSDK_CORE_PROJECT=floci-local",
                "-e", "CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=/floci/token", "-e", "CLOUDSDK_CORE_DISABLE_PROMPTS=1",
                CLI[platform], "gcloud"], []
    if platform == "oke":
        return [*base, "-e", "OCI_CLI_SUPPRESS_FILE_PERMISSIONS_WARNING=True", "--entrypoint", "oci", CLI[platform]], \
            ["--config-file", "/floci/config", "--profile", "FLOCI", "--endpoint", url]
    raise RuntimeError(f"No CLI route to Floci for {platform}")


def tools_image():
    chart = Path(__file__).resolve().parents[1] / "charts" / "tkeeper"
    return command("helm", "show", "values", str(chart), "--jsonpath",
                   "{.toolsImage.repository}:{.toolsImage.tag}@{.toolsImage.digest}")


def credentials(docker, volume, image):
    """Emulator-only credentials, in a volume: the Docker VM may not see this machine's folders."""
    with tempfile.TemporaryDirectory(prefix="wizard-pools-") as directory:
        key = Path(directory) / "key.pem"
        command("openssl", "genrsa", "-out", str(key), "2048")
        files = {"token": b"floci\n", "key.pem": key.read_bytes(), "config": (
            "[FLOCI]\nuser=ocid1.user.oc1..flocilocaluser0000000000000000000000000000000000000000000000\n"
            "fingerprint=aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99\n"
            f"tenancy={OCI_TENANCY}\nregion=us-ashburn-1\nkey_file=/floci/key.pem\n").encode()}
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(data), 0o644
            tar.addfile(entry, io.BytesIO(data))
    command(*docker, "volume", "create", volume)
    subprocess.run([*docker, "run", "--rm", "-i", "-u", "0", "-v", f"{volume}:/floci", "--entrypoint", "tar", image,
                    "-x", "-C", "/floci"], input=archive.getvalue(), check=True, timeout=120)


def stored_pool(api, platform, cluster):
    if platform == "eks":
        group = api("GET", f"/clusters/{cluster}/node-groups/tkeeper-keeper")[1]["nodegroup"]
        return group["labels"], group["taints"], group["capacityType"] == "ON_DEMAND", group["scalingConfig"]["desiredSize"]
    if platform == "gke":
        pool = api("GET", f"{GKE_CLUSTERS}/{cluster}/nodePools/tkeeper-keeper")[1]
        config = pool["config"]
        on_demand = not config.get("spot") and not config.get("preemptible")
        return config["labels"], config["taints"], on_demand, pool["initialNodeCount"] * len(pool["locations"])
    if platform == "aks":
        pool = api("GET", f"{AKS_CLUSTERS}/{cluster}/agentPools/tkeeper{AKS_VERSION}")[1]["properties"]
        return pool["nodeLabels"], pool["nodeTaints"], pool.get("scaleSetPriority", "Regular") == "Regular", pool["count"]
    pools = api("GET", f"/20180222/nodePools?compartmentId={OCI_TENANCY}")[1]
    summary = next(p for p in (pools if isinstance(pools, list) else pools["items"]) if p["name"] == "tkeeper-keeper")
    pool = api("GET", f"/20180222/nodePools/{summary['id']}")[1]
    domains = {p["availabilityDomain"] for p in pool["nodeConfigDetails"]["placementConfigs"]}
    return None, None, True, pool["nodeConfigDetails"]["size"] * (len(domains) == 3)


def check(platform, labels, taints, on_demand, size):
    problems = []
    if labels is not None and {k: labels.get(k) for k in LABEL} != LABEL:
        problems.append(f"labels {labels}")
    if taints is not None:
        effects = {"NO_SCHEDULE", "NoSchedule"}
        texts = [t for t in taints if isinstance(t, str)]
        found = any(t == "tkeeper.org/dedicated=true:NoSchedule" for t in texts) or any(
            isinstance(t, dict) and t.get("key") == TAINT["key"] and t.get("value") == TAINT["value"]
            and t.get("effect") in effects for t in taints)
        if not found:
            problems.append(f"taints {taints}")
    if not on_demand:
        problems.append("spot capacity")
    if size != 3:
        problems.append(f"{size} machines")
    if problems:
        raise RuntimeError(f"{platform} stored the pool with " + ", ".join(problems))


def parse_only(docker, platform):
    """Floci has no route for az to ARM: az parses each command, then stops only because nobody is signed in."""
    values = placeholders(platform, "wizard")
    for step in prerequisite("keeper-nodes")["platforms"][platform]["steps"]:
        argv = shlex.split(fill(step["run"], values))
        result = subprocess.run([*docker, "run", "--rm", CLI[platform], *argv], capture_output=True, text=True,
                                timeout=300)
        if "az login" not in result.stderr or "unrecognized arguments" in result.stderr:
            raise RuntimeError(f"{platform}: az rejected the landing's command: {result.stderr[-800:]}")
        print(f"{platform}: {' '.join(argv[:4])} ... parsed, stops at az login", flush=True)


def run(docker, platform):
    if platform == "aks":
        return parse_only(docker, platform)
    image, port, cloud, storage, network_key, *settings = EMULATORS[platform]
    settings = [s.replace("MOCK=false", "MOCK=true").replace("MOCKED=false", "MOCKED=true") for s in settings]
    network = f"wizard-pools-{uuid.uuid4().hex[:12]}"
    emulator = f"{network}-emulator"
    cluster = network
    command(*docker, "network", "create", network)
    try:
        command(*docker, "run", "-d", "--name", emulator, "--network", network, "-p", f"127.0.0.1::{port}",
                "-e", f"{storage}=memory", "-e", f"{network_key}={network}", *(f"--env={s}" for s in settings), image)
        endpoint = f"http://127.0.0.1:{host_port(docker, emulator, port)}"

        def api(method, path, body=None):
            return request(endpoint, method, path, body)

        wait_for(f"{platform} emulator", lambda: emulator_ready(api, cloud), timeout=60)
        PROVISION[platform](api, cluster)
        extra = {}
        if platform == "oke":
            items = lambda body: body if isinstance(body, list) else body["items"]
            extra["clusterId"] = items(api("GET", f"{OCI_CLUSTERS}?compartmentId={OCI_TENANCY}")[1])[0]["id"]
            vcn = items(api("GET", f"/20160918/vcns?compartmentId={OCI_TENANCY}")[1])[0]["id"]
            placements = []
            for index in (1, 2, 3):
                domain = f"Uocm:US-ASHBURN-AD-{index}"
                subnet = api("POST", "/20160918/subnets", {"compartmentId": OCI_TENANCY, "vcnId": vcn,
                                                            "cidrBlock": f"10.0.{index}.0/24", "availabilityDomain": domain})[1]
                placements.append({"availabilityDomain": domain, "subnetId": subnet["id"]})
            extra["placements"] = json.dumps(placements)
        credentials(docker, network, tools_image())
        prefix, suffix = cli(docker, network, platform, emulator, network)
        values = placeholders(platform, cluster) | extra
        if platform == "eks":
            trust = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                                        "Principal": {"Service": "ec2.amazonaws.com"}}]})
            for role in ("tkeeper-node", "ebs"):
                command(*prefix, "iam", "create-role", "--role-name", role, "--assume-role-policy-document", trust)
        steps = list(prerequisite("keeper-nodes")["platforms"][platform]["steps"])
        steps += prerequisite("storage")["platforms"][platform].get("steps", [])
        for step in steps:
            argv = shlex.split(fill(step["run"], values))
            if argv[0] == "kubectl":
                continue
            result = subprocess.run([*prefix, *argv[1:], *suffix], capture_output=True, text=True, timeout=300)
            status = "ok" if result.returncode == 0 else f"exit {result.returncode}"
            print(f"{platform}: {argv[0]} {' '.join(argv[1:4])} ... {status}", flush=True)
            if result.returncode:
                print(result.stderr[-1500:], file=sys.stderr, flush=True)
                if not step.get("optional"):
                    raise RuntimeError(f"{platform}: the landing's command failed")
        stored = stored_pool(api, platform, cluster)
        check(platform, *stored)
        kept = "with the keeper label and taint" if stored[1] is not None else "across three availability domains"
        print(f"{platform}: Floci stored a 3-machine on-demand pool {kept}", flush=True)
    finally:
        command(*docker, "rm", "-fv", emulator)
        command(*docker, "network", "rm", network)
        subprocess.run([*docker, "volume", "rm", "-f", network], capture_output=True, check=False)


def main():
    parser = argparse.ArgumentParser(description="Check the landing's node pool commands with official cloud CLIs.")
    parser.add_argument("platform", choices=[*CLI, "all"])
    parser.add_argument("--docker-context", required=True)
    args = parser.parse_args()
    docker = ("docker", "--context", args.docker_context)
    failures = []
    for platform in CLI if args.platform == "all" else (args.platform,):
        try:
            run(docker, platform)
        except (OSError, RuntimeError, KeyError, StopIteration, subprocess.SubprocessError) as error:
            print(f"{platform}: {error!r}", file=sys.stderr)
            failures.append(platform)
    if failures:
        sys.exit(f"Failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
