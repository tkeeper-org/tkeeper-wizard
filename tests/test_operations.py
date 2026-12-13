import json
import re
import unittest

import yaml

from test_chart import CHART, manifests


CONTRACT = json.loads((CHART / "operations.json").read_text())
CHART_VERSION = yaml.safe_load((CHART / "Chart.yaml").read_text())["version"]
PUBLISHED = "oci://quay.io/tkeeper/charts/tkeeper"
SCHEMA = json.loads((CHART / "values.schema.json").read_text())
PLACEHOLDER = re.compile(r"\{([A-Za-z]+)\}")


def schema_has(path):
    node = SCHEMA
    for part in path.split("."):
        node = node.get("items", node) if part.endswith("[]") else node
        node = node.get("properties", {}).get(part.removesuffix("[]"))
        if node is None:
            return False
        if part.endswith("[]"):
            node = node.get("items", {})
    return True


def prerequisite_parts():
    for entry in CONTRACT["prerequisites"]:
        yield entry["id"], entry
        for platform, part in entry.get("platforms", {}).items():
            yield f"{entry['id']} on {platform}", part


def steps(kind):
    for operation in CONTRACT["operations"]:
        for step in operation["steps"]:
            if kind in step:
                yield operation, step
    for name, part in prerequisite_parts():
        for step in part.get("steps", []):
            if kind in step:
                yield {"id": name}, step


class OperationsContractTest(unittest.TestCase):
    def test_locked_settings_match_the_installation_record(self):
        template = (CHART / "templates/installation.yaml").read_text()
        block = template.split("$settings := dict", 1)[1].split("-}}", 1)[0]
        recorded = set(re.findall(r'"([A-Za-z]+)" (?=[.($])', block)) | {"createFor"}
        self.assertEqual(set(CONTRACT["lockedAfterInstall"]), recorded)

    def test_value_paths_exist_in_the_schema(self):
        paths = [p for fields in CONTRACT["lockedAfterInstall"].values() for p in fields]
        paths += [p for _, step in steps("values") for p in step["values"]]
        paths += [p for _, part in prerequisite_parts() for p in [*part.get("values", {}), *part.get("fields", {})]]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(schema_has(path), path)

    def test_commands_use_known_placeholders(self):
        known = set(CONTRACT["placeholders"])
        for kind in ("run", "pipe", "apply"):
            for operation, step in steps(kind):
                with self.subTest(operation=operation["id"], command=step[kind]):
                    self.assertLessEqual(set(PLACEHOLDER.findall(step[kind])), known)

    def test_chart_commands_pin_the_chart_version(self):
        for operation, step in steps("run"):
            if "{chart}" in step["run"]:
                with self.subTest(operation=operation["id"], command=step["run"]):
                    self.assertIn("{chart} --version {chartVersion} ", step["run"])
        self.assertIn(PUBLISHED, CONTRACT["placeholders"]["chart"])

    def test_documented_commands_install_this_chart_version(self):
        root = CHART.parents[1]
        for document in ("README.md", "docs/kubernetes.md"):
            text = (root / document).read_text()
            with self.subTest(document=document):
                self.assertNotRegex(text, r"(?<![\w/])charts/tkeeper -")
                references = re.findall(re.escape(PUBLISHED) + r" --version (\S+)", text)
                self.assertTrue(references)
                self.assertEqual(set(references), {CHART_VERSION})
                self.assertLessEqual(set(re.findall(r"tkeeper-wizard/v([0-9][^/]*)/", text)), {CHART_VERSION})

    def test_setups_and_verification_are_declared(self):
        setups = set(SCHEMA["properties"]["setup"]["enum"])
        for operation in CONTRACT["operations"]:
            with self.subTest(operation=operation["id"]):
                self.assertLessEqual(set(operation["setups"]), setups)
                self.assertLessEqual(set(operation["verified"]), set(CONTRACT["verification"]))

    def test_prerequisites_name_known_setups_and_platforms(self):
        setups = set(SCHEMA["properties"]["setup"]["enum"])
        for entry in CONTRACT["prerequisites"]:
            with self.subTest(prerequisite=entry["id"]):
                self.assertLessEqual(set(entry["setups"]), setups)
                self.assertLessEqual(set(entry.get("platforms", {})), set(CONTRACT["platforms"]))
                self.assertLessEqual(set(entry.get("verified", [])), set(CONTRACT["verification"]))
                for part in entry.get("platforms", {}).values():
                    self.assertLessEqual(set(part.get("verified", [])), set(CONTRACT["verification"]))

    def test_repeated_steps_name_a_declared_list(self):
        for kind in ("run", "apply"):
            for operation, step in steps(kind):
                if "each" in step:
                    with self.subTest(operation=operation["id"], command=step[kind]):
                        self.assertIn(step["each"], CONTRACT["lists"])

    def test_exposures_reach_envoys_service(self):
        gateway = next(e for e in CONTRACT["prerequisites"] if e["id"] == "gateway")
        manifest = next(step["apply"] for step in gateway["steps"] if "apply" in step)
        for exposure, entry in CONTRACT["exposures"].items():
            self.assertLessEqual(set(entry["loadBalancerAnnotations"]), set(CONTRACT["platforms"]))
            for platform in CONTRACT["platforms"]:
                annotations = entry["loadBalancerAnnotations"].get(platform, {})
                with self.subTest(exposure=exposure, platform=platform):
                    filled = manifest.replace("{loadBalancerAnnotations}", json.dumps(annotations))
                    documents = {doc["kind"]: doc for doc in yaml.safe_load_all(filled)}
                    proxy = documents["EnvoyProxy"]
                    self.assertEqual(proxy["spec"]["provider"]["kubernetes"]["envoyService"]["annotations"], annotations)
                    reference = documents["GatewayClass"]["spec"]["parametersRef"]
                    self.assertEqual((reference["kind"], reference["name"], reference["namespace"]),
                                     ("EnvoyProxy", proxy["metadata"]["name"], proxy["metadata"]["namespace"]))
        self.assertTrue(CONTRACT["exposures"]["internal"]["loadBalancerAnnotations"].keys() >= {"eks", "gke", "aks", "oke"})

    def test_platform_storage_matches_the_schema(self):
        targets = set(SCHEMA["properties"]["storage"]["properties"]["createFor"]["enum"]) - {""}
        storage = next(e for e in CONTRACT["prerequisites"] if e["id"] == "storage")["platforms"]
        for platform, part in storage.items():
            with self.subTest(platform=platform):
                self.assertEqual(part["values"].get("storage.createFor"), platform if platform in targets else None)

    def test_kubectl_targets_exist_in_the_rendered_chart(self):
        resources = manifests("cluster-gke")
        kinds = {"deploy": "Deployment", "configmap": "ConfigMap", "pod": "StatefulSet"}
        exposed = {"service": {"type": "LoadBalancer", "loadBalancerSourceRanges": ["198.51.100.0/24"]}}
        others = [{"ipBlock": {"cidr": "198.51.100.0/24"}}]
        remote = [{"id": i, "internalUrl": f"https://p{i}.example.com:9090", "publicUrl": f"https://p{i}.example.com:8080"}
                  for i in (3, 4)]
        resources |= manifests("cluster-gke", setup="federation", party="a", bootToken={"existingSecret": "b"},
                               networkPolicy={"egress": {"remotePeers": others}, "internal": {"from": others},
                                              "public": {"from": others}},
                               hub={"oci": {"existingSecret": "r", "host": "registry.example.com"}},
                               cluster={"name": "acme", "peers": [{"id": 1}, {"id": 2, "internal": exposed,
                                                                             "public": exposed}, *remote]})
        kinds["service"] = "Service"
        for operation, step in steps("run"):
            command = step["run"]
            if not command.startswith("kubectl") or "{node}" in command:
                continue
            filled = command.replace("{cluster}", "acme").replace("{peer}", "2")
            targets = re.findall(r"\b(deploy|configmap|pod|service)[/ ]((?:acme-[a-z0-9-]+ ?)+)", filled)
            with self.subTest(operation=operation["id"], command=command):
                for kind, names in targets:
                    for name in names.split():
                        name = name.removesuffix("-0") if kind == "pod" else name
                        self.assertIn((kinds[kind], name), resources)
                        if operation["id"] == "peer-exposure":
                            self.assertEqual(resources[kinds[kind], name]["spec"].get("type"), "LoadBalancer", name)
