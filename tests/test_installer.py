"""Run the same Bash entry point that ships in the chart and deployment ZIP."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_chart import CHART


CLIENT = """#!/usr/bin/env bash
echo "$(basename "$0") $*" >> calls
case "$*" in
    "config current-context") echo "${CONTEXT:-lab}" ;;
    *"config view"*) echo https://cluster.test ;;
    *"get namespace kube-system"*) echo "${CLUSTER:-cluster-1}" ;;
    *"get namespace/gateway-system"*) echo namespace/gateway-system ;;
    *"get crd gateways."*) echo "${GATEWAY:-}" ;;
    *"get deployment envoy-gateway"*) exit "${LOOKUP_STATUS:-0}" ;;
    *"list -n"*) echo "${INSTALLED:-}" ;;
    *"auth can-i"*) exit "${ACCESS:-0}" ;;
esac
"""

PLAN = """package='TKeeper test'
tools=(helm kubectl)
namespace=tkeeper
release=demo
handoff='Open Hub'
preview() { helm template demo; }
add install namespace/gateway-system Namespace '' ''
step_1() { echo duplicate >> actions; }
add install gateway-api Gateway '' ''
step_2() { echo "gateway=$gateway_api" >> actions; }
add optional '' Optional '' ''
step_3() { echo optional >> actions; }
add install dns DNS '' 'Point DNS at this address'
step_4() { echo edge.test; }
add install envoy Install '' ''
step_5() {
    echo install >> actions
    exit_if_failed
    echo installed >> actions
}
exit_if_failed() { return "${FAIL:-0}"; }
add install '' Test '' ''
step_6() { helm test demo; echo test >> actions; }
add terminal '' Forward '' ''
step_7() { echo forward >> actions; }
add maintenance '' Uninstall '' ''
step_8() { echo uninstall >> actions; }
"""


class InstallerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        for tool in ('helm', 'kubectl'):
            client = self.path / tool
            client.write_text(CLIENT)
            client.chmod(0o700)
        shutil.copy(CHART / "commands.sh", self.path)
        self.plan = self.path / "steps.sh"
        self.plan.write_text(PLAN)
        self.values = self.path / "values.yaml"
        self.values.write_text("test: true\n")
        self.progress = self.path / ".tkeeper-progress"
        self.actions = self.path / "actions"

    def run_script(self, action, answers="", *, success=True, **env):
        result = subprocess.run(["bash", "commands.sh", action], cwd=self.path, capture_output=True, timeout=10,
                                text=True, input=answers, env={**os.environ, "PATH": f"{self.path}:{os.environ['PATH']}", **env})
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_check_and_cancel_have_no_side_effects(self):
        self.assertIn("Uninstall", self.run_script("list"))
        self.assertFalse((self.path / "calls").exists())
        self.run_script("check")
        self.run_script("install", "n\n", success=False)
        self.run_script("install", "y\n", INSTALLED="demo", success=False)
        self.run_script("install", "y\n", ACCESS="1", success=False)
        self.run_script("install", "y\n", LOOKUP_STATUS="1", success=False)
        self.run_script("install", "y\n", GATEWAY="v1.5.0", success=False)
        self.assertFalse(self.actions.exists())
        self.assertFalse(self.progress.exists())

    def test_failure_retries_only_the_unfinished_step(self):
        failed = self.run_script("install", "y\ny\n", FAIL="13", success=False)
        self.assertIn("Stopped at step 5", failed)
        self.assertEqual(self.actions.read_text(), "gateway=true\ninstall\n")
        self.assertFalse((self.path / ".tkeeper-lock").exists())
        self.run_script("install", "y\n", CONTEXT="other", success=False)
        self.run_script("install", "y\n", CLUSTER="rebuilt", success=False)
        original = self.plan.read_text()
        self.plan.write_text(original + "\n")
        self.run_script("install", "y\n", success=False)
        self.plan.write_text(original)
        self.assertIn("Open Hub", self.run_script("install", "y\n"))
        self.assertIn("bash commands.sh 7", self.run_script("install"))
        self.assertEqual(self.actions.read_text(), "gateway=true\ninstall\ninstall\ninstalled\ntest\n")
        self.assertIn("helm --kube-context lab test demo", (self.path / "calls").read_text())

    def test_dns_pause_existing_api_and_independent_commands(self):
        output = self.run_script("install", "y\nn\n", GATEWAY="v1.6.3 gateways.gateway.networking.k8s.io", success=False)
        self.assertLess(output.index("edge.test"), output.index("Point DNS"))
        self.assertEqual(self.actions.read_text(), "gateway=false\n")
        progress = self.progress.read_bytes()
        self.run_script("3")
        self.assertEqual(self.progress.read_bytes(), progress)
        self.run_script("install", "y\ny\n")
        self.assertEqual(self.actions.read_text(), "gateway=false\noptional\ninstall\ninstalled\ntest\n")

    def test_existing_lock_blocks_a_second_installer(self):
        lock = self.path / ".tkeeper-lock"
        lock.mkdir()
        self.assertIn("locked", self.run_script("install", "y\ny\n", success=False))
        self.assertTrue(lock.exists())
        self.assertFalse(self.actions.exists())

    def test_missing_certificate_files_stop_before_provisioning(self):
        self.plan.write_text(PLAN.replace("add install envoy", "add install tls-files"))
        for filename in ("hub.crt", "hub.key"):
            self.assertIn("hub.key", self.run_script("install", "y\ny\n", success=False))
            self.assertFalse(self.actions.exists())
            (self.path / filename).write_text("fixture")
        self.run_script("check")

    def test_partner_confirmation_and_updated_values_are_both_required(self):
        self.plan.write_text(PLAN.split("add install namespace")[0] + """
add install '' Export '' ''
step_1() { echo export >> actions; }
add install exchange Upgrade '' 'Check both fingerprints'
step_2() { echo upgrade >> actions; }
""")
        self.assertIn("Replace values.yaml", self.run_script("install", "y\ny\n", success=False))
        self.values.write_text("peers: [public-certificates]\n")
        self.run_script("install", "y\nn\n", success=False)
        self.assertEqual(self.actions.read_text(), "export\n")
        self.run_script("install", "y\ny\n")
        self.assertEqual(self.actions.read_text(), "export\nupgrade\n")
        self.assertNotIn("public-certificates", self.progress.read_text())
