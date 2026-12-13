import base64
import json
import subprocess
import tempfile
import time
from pathlib import Path


SESSION = Path(__file__).parent / "floci" / "session.py"


def wait_for(label, check, timeout=300):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(2)
    raise TimeoutError(f"Timed out waiting for {label}")


def custodians(home):
    gpg = ["gpg", "--homedir", home, "--batch", "--quiet", "--pinentry-mode", "loopback", "--passphrase", ""]
    keys = []
    for index in range(3):
        identity = f"Custodian {index} <custodian{index}@example.invalid>"
        subprocess.run([*gpg, "--quick-gen-key", identity, "ed25519", "cert", "1d"], check=True)
        info = subprocess.check_output([*gpg, "--with-colons", "--list-keys", identity], text=True)
        fingerprint = next(line.split(":")[9] for line in info.splitlines() if line.startswith("fpr:"))
        subprocess.run([*gpg, "--quick-add-key", fingerprint, "cv25519", "encr", "1d"], check=True)
        keys.append(subprocess.check_output([*gpg, "--armor", "--export", fingerprint], text=True))
    return gpg, keys


def configmap(kubectl, name):
    return json.loads(subprocess.check_output([*kubectl, "get", "configmap/" + name, "-o", "json"]))["data"]


def secret(kubectl, name, key):
    return json.loads(subprocess.check_output([*kubectl, "get", "secret/" + name, "-o", "json"]))["data"][key]


def hub_session(kubectl, **args):
    """Runs the Hub session in the Hub pod of kubectl's namespace. Secrets travel over stdin/stdout only."""
    process = subprocess.run(
        [*kubectl, "exec", "-i", "deploy/demo-hub", "-c", "peer-certificates", "--",
         "python3", "-I", "-c", SESSION.read_text()],
        input=json.dumps(args), text=True, stdout=subprocess.PIPE, timeout=240,
    )
    if process.returncode:
        raise RuntimeError("Hub operation failed")
    return json.loads(process.stdout)


def initialize(kubectl, count, sso=None, trust=None, peers=None, refuse=()):
    """Initializes peers through Hub: every peer, then creates a key and signs; or only `peers`, after checking
    that keepers refuse this Hub's caller for the `refuse` peers. Returns the credentials and, per peer id,
    the two decrypted shares a custodian quorum would bring to unseal it."""
    extra = {"sso": sso} if sso else {}
    if peers is not None:
        extra["initialize"] = list(peers)
    if refuse:
        extra["refuseInit"] = list(refuse)
    trust = trust or configmap(kubectl, "demo-internal-trust")["ca.pem"]
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        gpg, keys = custodians(home)
        response = hub_session(kubectl, trust=trust, count=count, pgp=keys,
                               admin=secret(kubectl, "demo-keycloak-admin", "password"), **extra)
        shares = {str(peer): [subprocess.check_output([*gpg, "--decrypt"], input=base64.b64decode(share)).decode().strip()
                              for share in encrypted[:2]] for peer, encrypted in response["shares"].items()}
    return response["credentials"], shares


def unlock(kubectl, count):
    credentials, shares = initialize(kubectl, count)
    trust = configmap(kubectl, "demo-internal-trust")["ca.pem"]
    return lambda: hub_session(kubectl, trust=trust, count=count, credentials=credentials, unseal={"1": shares["1"]})
