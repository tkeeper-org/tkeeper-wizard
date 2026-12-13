import json
import re
import unittest

from test_chart import CHART, manifests


CONTRACT = json.loads((CHART / "operations.json").read_text())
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


def steps(kind):
    for operation in CONTRACT["operations"]:
        for step in operation["steps"]:
            if kind in step:
                yield operation, step


class OperationsContractTest(unittest.TestCase):
    def test_locked_settings_match_the_installation_record(self):
        template = (CHART / "templates/installation.yaml").read_text()
        block = template.split("$settings := dict", 1)[1].split("-}}", 1)[0]
        recorded = set(re.findall(r'"([A-Za-z]+)" (?=[.($])', block)) | {"createFor"}
        self.assertEqual(set(CONTRACT["lockedAfterInstall"]), recorded)

    def test_value_paths_exist_in_the_schema(self):
        paths = [p for fields in CONTRACT["lockedAfterInstall"].values() for p in fields]
        paths += [p for _, step in steps("values") for p in step["values"]]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(schema_has(path), path)

    def test_commands_use_known_placeholders(self):
        known = set(CONTRACT["placeholders"])
        for operation, step in steps("run"):
            with self.subTest(operation=operation["id"], command=step["run"]):
                self.assertLessEqual(set(PLACEHOLDER.findall(step["run"])), known)

    def test_setups_and_verification_are_declared(self):
        setups = set(SCHEMA["properties"]["setup"]["enum"])
        for operation in CONTRACT["operations"]:
            with self.subTest(operation=operation["id"]):
                self.assertLessEqual(set(operation["setups"]), setups)
                self.assertLessEqual(set(operation["verified"]), set(CONTRACT["verification"]))

    def test_kubectl_targets_exist_in_the_rendered_chart(self):
        resources = manifests("cluster-gke")
        kinds = {"deploy": "Deployment", "configmap": "ConfigMap", "pod": "StatefulSet"}
        for operation, step in steps("run"):
            command = step["run"]
            if not command.startswith("kubectl"):
                continue
            filled = command.replace("{cluster}", "acme").replace("{peer}", "2")
            target = re.search(r"\b(deploy|configmap|pod)[/ ]([a-z0-9-]+)", filled)
            with self.subTest(operation=operation["id"], command=command):
                kind, name = target.groups()
                if kind == "pod":
                    name = name.removesuffix("-0")
                self.assertIn((kinds[kind], name), resources)
