import json
import subprocess
import unittest
from pathlib import Path

import yaml


CHART = Path(__file__).resolve().parents[1] / "charts" / "tkeeper"
EXAMPLES = CHART / "examples"
IMAGES = json.loads((CHART / "files/images.json").read_text())


def helm(*args, values=None):
    return subprocess.run(["helm", *map(str, args)], capture_output=True, text=True, input=json.dumps(values or {}))


def render(example="evaluation", *args, **values):
    return helm("template", "smoke", CHART, "-n", "smoke", "-f", EXAMPLES / f"{example}.yaml",
                "-f", "-", *args, values=values)


def manifests(example="evaluation", *args, **values):
    result = render(example, *args, **values)
    if result.returncode:
        raise AssertionError(result.stderr)
    documents = yaml.load_all(result.stdout, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in documents if doc}


def pod(resources, name, kind="StatefulSet"):
    return resources[kind, name]["spec"]["template"]["spec"]


def env(container):
    return {entry["name"]: entry.get("value", entry.get("valueFrom")) for entry in container["env"]}


def manifest(resources, name="acme"):
    return json.loads(resources["ConfigMap", name + "-hub"]["data"]["manifest.json"])


class ChartTest(unittest.TestCase):
    def test_examples(self):
        for example in sorted(EXAMPLES.glob("*.yaml")):
            with self.subTest(example=example.stem):
                lint = helm("lint", CHART, "-f", example, "--strict")
                self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
                manifests(example.stem)

    def test_published_images_for_each_edition(self):
        for edition in ("ai", "digital-assets", "agentic-finance", "pki"):
            with self.subTest(edition=edition):
                resources = manifests(edition=edition)
                for peer in range(1, 4):
                    keeper, = pod(resources, f"demo-{peer}")["containers"]
                    self.assert_image(keeper, f"tkeeper/keeper-{edition}:5.0.0-rc.1")
                backend, frontend, _ = pod(resources, "demo-hub", "Deployment")["containers"]
                self.assert_image(backend, "tkeeper/hub:0.2.0-rc.2")
                self.assert_image(frontend, "tkeeper/hub-frontend:0.2.0-rc.2")
                keycloak, = pod(resources, "demo-keycloak", "Deployment")["containers"]
                self.assert_image(keycloak, "keycloak/keycloak:26.8.2")

    def assert_image(self, container, ref):
        image = "quay.io/" + ref
        self.assertEqual(container["image"], image + "@" + IMAGES[image])

    def test_solo_external_services(self):
        database = {"url": "jdbc:postgresql://db.example:5433/hub?sslmode=verify-full", "existingSecret": "db"}
        resources = manifests("solo", hub={"database": database}, edge={"type": "ingress",
                              "ingress": {"tlsSecretName": "edge"}})
        self.assertNotIn(("StatefulSet", "acme-postgres"), resources)
        self.assertNotIn(("Service", "acme-1-internal"), resources)
        self.assertEqual(manifest(resources)["cluster"]["threshold"], 1)
        backend = pod(resources, "acme-hub", "Deployment")["containers"][0]
        self.assertEqual(env(backend)["HUB_DATABASE_URL"], database["url"])
        self.assertEqual(env(backend)["HUB_DATABASE_PASSWORD"]["secretKeyRef"]["name"], "db")
        self.assertEqual(resources["Ingress", "acme-hub"]["spec"]["tls"][0]["secretName"], "edge")
        rules = resources["NetworkPolicy", "acme-hub"]["spec"]["egress"]
        self.assertIn(5433, [p["port"] for rule in rules for p in rule["ports"]])

    def test_split_namespaces_and_initiators(self):
        resources = manifests("cluster-gke")
        peers = manifest(resources)["cluster"]["peers"]
        for index, peer in enumerate(peers, 1):
            name = f"acme-{index}"
            namespace = f"tkeeper-{index}"
            self.assertEqual(peer["publicUrl"], f"https://{name}-public.{namespace}.svc:8080")
            self.assertEqual(peer["coordinator"], index < 3)
            workload = resources["StatefulSet", name]
            self.assertEqual(workload["metadata"]["namespace"], namespace)
            self.assertEqual(resources["Namespace", namespace]["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
            spec = pod(resources, name)
            keeper = spec["containers"][0]
            self.assertEqual(env(keeper)["KEEPER_COORDINATOR_ENABLED"], str(index < 3).lower())
            self.assertFalse(any(m["name"] == "kube-api" for m in keeper["volumeMounts"]))
            anti = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
            self.assertEqual(set(anti["namespaces"]), {"tkeeper-1", "tkeeper-2", "tkeeper-3"})
            self.assertIn({"key": "tkeeper.org/peer", "operator": "Exists"}, anti["labelSelector"]["matchExpressions"])

    def test_federated_parties_agree_on_membership_and_limit_ingress(self):
        clusters = []
        for index, party in enumerate("abc", 1):
            example = "federation-" + party
            resources = manifests(example)
            cluster = manifest(resources)["cluster"]
            local_peer = cluster["peers"][index - 1]
            self.assertEqual(local_peer["publicUrl"], f"https://acme-{index}-public.tkeeper.svc:8080")
            for remote in cluster["peers"]:
                if remote["id"] != index:
                    self.assertIn(f"keeper-{remote['id']}.", remote["publicUrl"])
            clusters.append((cluster["threshold"], [p["id"] for p in cluster["peers"]]))
            name = f"acme-{index}"
            local = [n for kind, n in resources if kind == "StatefulSet" and n != "acme-postgres"]
            self.assertEqual(local, [name])
            values = yaml.safe_load((EXAMPLES / f"{example}.yaml").read_text())
            peer = values["cluster"]["peers"][index - 1]
            for api, suffix in (("internal", "-internal-external"), ("public", "-public")):
                service = resources["Service", name + suffix]["spec"]
                self.assertEqual(service["loadBalancerSourceRanges"], peer[api]["service"]["loadBalancerSourceRanges"])
                self.assertTrue(service["publishNotReadyAddresses"])
            for component in (name, "acme-hub"):
                rules = resources["NetworkPolicy", component]["spec"]["egress"]
                self.assertIn(values["networkPolicy"]["egress"]["remotePeers"], [r.get("to") for r in rules])
        self.assertEqual(clusters[0], clusters[1])
        self.assertEqual(clusters[0], clusters[2])

    def test_upgrade_preserves_claims_and_defers_recovery_to_selected_peers(self):
        initial = manifests("cluster-gke")
        maintenance = manifests("cluster-gke", "--is-upgrade", recoveryPeers=[1, 3])
        for i in range(1, 4):
            name = f"acme-{i}"
            workload = maintenance["StatefulSet", name]["spec"]
            self.assertEqual(workload["updateStrategy"]["type"], "OnDelete")
            self.assertEqual(workload["volumeClaimTemplates"], initial["StatefulSet", name]["spec"]["volumeClaimTemplates"])
            self.assertEqual(workload["persistentVolumeClaimRetentionPolicy"], {"whenDeleted": "Retain", "whenScaled": "Retain"})
            self.assertEqual(maintenance["PodDisruptionBudget", name]["spec"]["minAvailable"], 1)
            keeper = pod(maintenance, name)["containers"][0]
            self.assert_image(keeper, "tkeeper/keeper-" + ("digital-assets" if i == 2 else "recovery") + ":5.0.0-rc.1")
            config = maintenance["ConfigMap", name + "-config"]["data"]["application.conf"]
            self.assertEqual("recovery = true" in config, i != 2)

    def test_cloud_exclusions_and_storage(self):
        resources = manifests("solo")
        affinity = pod(resources, "acme-1")["affinity"]["nodeAffinity"]
        term, = affinity["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        exclusions = {item["key"]: item["values"] for item in term["matchExpressions"] if item["operator"] == "NotIn"}
        for label, value in (("eks.amazonaws.com/compute-type", "auto"), ("eks.amazonaws.com/capacityType", "SPOT"),
                             ("cloud.google.com/gke-provisioning", "spot"), ("kubernetes.azure.com/priority", "spot"),
                             ("oci.oraclecloud.com/oke-is-preemptible", "true")):
            self.assertIn(value, exclusions[label])
        claim, = resources["StatefulSet", "acme-1"]["spec"]["volumeClaimTemplates"]
        self.assertEqual(claim["spec"]["storageClassName"], "tkeeper-retain")
        pg = pod(resources, "acme-postgres")
        volume = next(v for v in pg["volumes"] if v["name"] == "data")
        postgres = resources["PersistentVolumeClaim", volume["persistentVolumeClaim"]["claimName"]]
        self.assertEqual(postgres["metadata"]["annotations"]["helm.sh/resource-policy"], "keep")
        self.assertEqual(postgres["spec"]["storageClassName"], "tkeeper-retain")

    def test_invalid_values(self):
        cases = (
            ("evaluation", "cluster.threshold=3", "1 < cluster.threshold < peers"),
            ("federation-a", "localPeers={1,2}", "enough to reach threshold"),
            ("federation-a", "cluster.peers[1].internalUrl=", "explicit internalUrl"),
            ("solo", "networkPolicy.enabled=false", "networkPolicy.enabled is required"),
            ("solo", "image.tag=custom", "image.digest"),
            ("evaluation", "image.repository=quay.io/tkeeper/keeper-recovery", "match edition"),
            ("evaluation", "image.repository=quay.io/tkeeper/keeper-pki", "match edition"),
            ("evaluation", "keycloak.image.repository=example.org/unpublished", "quay.io/keycloak/keycloak"),
            ("evaluation", "hub.image.backend.tag=custom", "same release tag"),
            ("solo", "toolsImage.digest=", "toolsImage.digest"),
            ("solo", "storage.className=", "storage.className"),
            ("solo", "storage.accessModes={ReadWriteMany}", "storage.accessModes"),
            ("solo", "scheduling.extraAffinity.nodeAffinity.other=foo", "cannot replace"),
            ("solo", "disruption.blockEviction=false", "blockEviction"),
            ("evaluation", "recoveryPeers={1}", "maintenance upgrades"),
            ("evaluation", "hub.host=hub.example:8443", "hub.host must be a DNS name"),
            ("evaluation", "keycloak.host=sso.example:8443", "keycloak.host must be a DNS name"),
            ("evaluation", "hub.oci.host=oci.example:8443", "hub.oci.host must be a DNS name"),
        )
        for example, value, message in cases:
            with self.subTest(example=example, value=value):
                result = render(example, "--set", value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_retained_csi_class_per_cloud(self):
        providers = {"eks": "ebs.csi.aws.com", "gke": "pd.csi.storage.gke.io",
                     "aks": "disk.csi.azure.com", "oke": "blockvolume.csi.oraclecloud.com"}
        for platform, provisioner in providers.items():
            with self.subTest(platform=platform):
                resources = manifests("solo", storage={"createFor": platform, "size": "50Gi"},
                                      postgres={"storage": {"size": "50Gi"}})
                storage = resources["StorageClass", "tkeeper-retain"]
                self.assertEqual(storage["provisioner"], provisioner)
                self.assertEqual(storage["reclaimPolicy"], "Retain")
                self.assertEqual(storage["volumeBindingMode"], "WaitForFirstConsumer")
        for size, field in (("20Gi", "storage.size"), ("50Gi", "postgres.storage.size")):
            result = render("solo", storage={"createFor": "oke", "size": size})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(field, result.stderr)

    def test_jwks_cache_lifetime_limits_and_peer_config(self):
        for age in ("15m", "900s", "169h"):
            result = render(auth={"jwksMaxAge": age})
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("auth.jwksMaxAge", result.stderr)
        resources = manifests(auth={"jwksMaxAge": "7d"})
        for peer in range(1, 4):
            config = resources["ConfigMap", f"demo-{peer}-config"]["data"]["application.conf"]
            issuers = json.loads(config.split("jwt.issuers = ")[1].splitlines()[0])
            self.assertEqual(issuers[0]["jwks-max-age"], "7d")
