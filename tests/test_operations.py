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
    """Every part of a prerequisite the landing may show: the entry, and the parts for a platform, an exposure,
    a DNS provider and a provider through the cluster's cloud identity."""
    for entry in CONTRACT["prerequisites"]:
        yield entry["id"], entry
        for platform, part in entry.get("platforms", {}).items():
            yield f"{entry['id']} on {platform}", part
        for exposure, part in entry.get("exposures", {}).items():
            yield f"{entry['id']} for {exposure}", part
            for provider, choice in part.get("dnsProviders", {}).items():
                yield f"{entry['id']} with {provider}", choice
                for platform, identity in choice.get("workloadIdentity", {}).items():
                    yield f"{entry['id']} with {provider} on {platform}", identity


def dns_providers():
    for entry in CONTRACT["prerequisites"]:
        for part in entry.get("exposures", {}).values():
            yield from part.get("dnsProviders", {}).items()


def placeholders_in(values):
    return set(PLACEHOLDER.findall(json.dumps(values)))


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
        for name, part in prerequisite_parts():
            with self.subTest(part=name):
                self.assertLessEqual(placeholders_in(part.get("values", {})), known)

    def test_answers_steps_depend_on_are_declared(self):
        answers = {"certificate": set(CONTRACT["certificates"]), "exposure": set(CONTRACT["exposures"])}
        conditional = [*CONTRACT["operations"], *CONTRACT["prerequisites"]]
        conditional += [step for operation in CONTRACT["operations"] for step in operation["steps"]]
        conditional += [step for _, part in prerequisite_parts() for step in part.get("steps", [])]
        for item in conditional:
            for answer, value in item.get("when", {}).items():
                with self.subTest(item=item.get("id", item.get("run")), answer=answer):
                    self.assertIn(value, answers[answer])
        for certificate in CONTRACT["certificates"].values():
            for path in certificate["values"]:
                self.assertTrue(schema_has(path), path)

    def test_dns_providers_render_the_issuer_the_chart_supports(self):
        providers = set(SCHEMA["properties"]["edge"]["properties"]["tls"]["properties"]["letsencrypt"]["properties"]
                        ["dns"]["properties"]["provider"]["enum"]) - {""}
        offered = dict(dns_providers())
        self.assertEqual(set(offered), providers)
        solvers = {"cloudflare": "cloudflare", "route53": "route53", "azuredns": "azureDNS", "clouddns": "cloudDNS",
                   "rfc2136": "rfc2136"}
        cert_manager = next(e for e in CONTRACT["prerequisites"] if e["id"] == "cert-manager")
        for provider, choice in offered.items():
            for platform, part in [(None, choice), *choice.get("workloadIdentity", {}).items()]:
                with self.subTest(provider=provider, platform=platform):
                    values = {**CONTRACT["certificates"]["letsencrypt"]["values"],
                              **cert_manager["exposures"]["internal"]["values"], **part["values"]}
                    filled = {key: PLACEHOLDER.sub("ns1.acme.com:53" if "nameserver" in key else "x", value)
                              if isinstance(value, str) else value for key, value in values.items()}
                    tree = {}
                    for path, value in filled.items():
                        *parents, leaf = path.split(".")
                        node = tree
                        for parent in parents:
                            node = node.setdefault(parent, {})
                        node[leaf] = value
                    resources = manifests("solo", **tree)
                    solver, = resources["Issuer", "acme-letsencrypt"]["spec"]["acme"]["solvers"]
                    self.assertEqual(list(solver["dns01"]), [solvers[provider]])
                    secret = solver["dns01"][solvers[provider]]
                    uses_secret = "acme-dns" in json.dumps(secret)
                    self.assertEqual(uses_secret, platform is None, secret)
                    if uses_secret:
                        creates = " ".join(step["run"] for step in part["steps"] if "run" in step)
                        self.assertIn("kubectl create secret generic acme-dns -n gateway-system", creates)

    def test_gateway_serves_the_certificate_cert_manager_writes(self):
        gateway = next(e for e in CONTRACT["prerequisites"] if e["id"] == "gateway")
        manifest = next(step["apply"] for step in gateway["steps"] if "apply" in step)
        documents = {(doc["kind"], doc["metadata"]["name"]): doc
                     for doc in yaml.safe_load_all(manifest.replace("{loadBalancerAnnotations}", "{}"))}
        listeners = {listener["name"]: listener for listener in documents["Gateway", "public"]["spec"]["listeners"]}
        self.assertEqual((listeners["http"]["port"], listeners["http"]["allowedRoutes"]["namespaces"]["from"]),
                         (80, "Same"))
        https = listeners["https"]
        self.assertEqual(https["tls"]["certificateRefs"], [{"kind": "Secret", "name": "public-tls"}])
        redirect = documents["HTTPRoute", "https-redirect"]["spec"]
        self.assertEqual(redirect["parentRefs"], [{"name": "public", "sectionName": "http"}])
        own = [step for step in gateway["steps"] if "public-tls" in step.get("run", "")]
        self.assertEqual([step.get("when") for step in own], [{"certificate": "own"}])

        tree = {}
        for path, value in gateway["values"].items():
            *parents, leaf = path.split(".")
            node = tree
            for parent in parents:
                node = node.setdefault(parent, {})
            node[leaf] = value
        resources = manifests("solo", **tree)
        certificate = resources["Certificate", "acme-public"]
        self.assertEqual((certificate["metadata"]["namespace"], certificate["spec"]["secretName"]),
                         (documents["Gateway", "public"]["metadata"]["namespace"], "public-tls"))
        wait = next(step["run"] for _, step in steps("run") if "certificate/" in step["run"])
        self.assertIn("-n gateway-system certificate/{cluster}-public ", wait)
        replace = next(o for o in CONTRACT["operations"] if o["id"] == "replace-certificate")
        self.assertIn("kubectl create secret tls public-tls -n gateway-system ", replace["steps"][0]["run"])

    def test_cert_manager_version_is_pinned_once(self):
        versions = {re.search(r"--version (\S+)", step["run"]).group(1)
                    for _, step in steps("run") if "jetstack/charts/cert-manager" in step["run"]}
        self.assertEqual(len(versions), 1, versions)
        self.assertRegex(versions.pop(), r"^v[0-9]+\.[0-9]+\.[0-9]+$")

    def test_chart_commands_pin_the_chart_version(self):
        for operation, step in steps("run"):
            if "{chart}" in step["run"]:
                with self.subTest(operation=operation["id"], command=step["run"]):
                    self.assertIn("{chart} --version {chartVersion} ", step["run"])
        self.assertIn(PUBLISHED, CONTRACT["placeholders"]["chart"])

    def test_readme_uses_the_latest_stable_chart_and_its_example(self):
        text = (CHART.parents[1] / "README.md").read_text()
        self.assertIn(f"helm pull {PUBLISHED} --untar\n", text)
        self.assertRegex(text, r"helm install demo \./tkeeper .* -f \./tkeeper/examples/evaluation\.yaml\n")

    def test_kubernetes_guide_pins_this_chart_version(self):
        text = (CHART.parents[1] / "docs/kubernetes.md").read_text()
        self.assertNotRegex(text, r"(?<![\w/])charts/tkeeper -")
        references = re.findall(re.escape(PUBLISHED) + r" --version (\S+)", text)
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
