"""Run inside the disposable Hub pod. Secrets and shares only travel over stdin/stdout."""

import base64
import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


HUB = "http://localhost:4174"
TOKEN = "/protocol/openid-connect/token"
PERMISSIONS = ["tkeeper.system.init", "tkeeper.system.unseal", "tkeeper.dkg.create",
               "tkeeper.key.*.public", "tkeeper.key.*.sign", "tkeeper.key.*.verify"]
params = json.load(sys.stdin)
SSO = params.get("sso", "https://demo-keycloak.wizard-smoke.svc:8443")
ADMIN = SSO + "/admin/realms/tkeeper"
context = ssl.create_default_context(cadata=params["trust"])


def call(url, token=None, body=None, form=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = None
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = urllib.parse.urlencode(form).encode()
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    if url.endswith("/signatures"):
        headers["Idempotency-Key"] = uuid.uuid4().hex
    try:
        req = urllib.request.Request(url, data, headers)
        with urllib.request.urlopen(req, context=context, timeout=90) as result:
            return json.loads(result.read() or "{}")
    except urllib.error.HTTPError as error:
        detail = json.loads(error.read() or "{}")
        sys.exit(f"{url}: HTTP {error.code}, {detail.get('code', detail.get('error'))}")


def refused(url, token, body):
    """HTTP status of a request expected to fail."""
    req = urllib.request.Request(url, json.dumps(body).encode(), {
        "Accept": "application/json", "Content-Type": "application/json", "Authorization": "Bearer " + token,
        "Idempotency-Key": uuid.uuid4().hex})
    try:
        with urllib.request.urlopen(req, context=context, timeout=90):
            return 200
    except urllib.error.HTTPError as error:
        return error.code


def provision():
    admin = call(SSO + "/realms/master" + TOKEN, form={
        "grant_type": "password", "client_id": "admin-cli", "username": "admin",
        "password": base64.b64decode(params["admin"]).decode(),
    })["access_token"]
    clients = ADMIN + "/clients"
    keeper = call(clients + "?clientId=tkeeper", admin)[0]["id"]
    hub = call(clients + "?clientId=tkeeper-hub", admin)[0]
    client = "wizard-" + uuid.uuid4().hex
    mappers = [dict(name=m["name"], protocol=m["protocol"], protocolMapper=m["protocolMapper"],
                    config=m["config"]) for m in hub["protocolMappers"] if m["protocolMapper"] == "oidc-audience-mapper"]
    call(clients, admin, {"clientId": client, "serviceAccountsEnabled": True, "standardFlowEnabled": False,
                          "publicClient": False, "protocolMappers": mappers})
    machine = call(clients + "?clientId=" + client, admin)[0]["id"]
    account = call(clients + "/" + machine + "/service-account-user", admin)["id"]
    roles = clients + "/" + keeper + "/roles"
    for role in PERMISSIONS:
        if not call(roles + "?search=" + role, admin):
            call(roles, admin, {"name": role})
    granted = [role for role in call(roles, admin) if role["name"] in PERMISSIONS]
    call(ADMIN + "/users/" + account + "/role-mappings/clients/" + keeper, admin, granted)
    secret = call(clients + "/" + machine + "/client-secret", admin)["value"]
    return {"grant_type": "client_credentials", "client_id": client, "client_secret": secret}


def list_peers(hub):
    """Peers as Hub sees them, once Hub reaches every one: keepers on a busy node may still be starting."""
    for _ in range(60):
        try:
            return hub("system/peers")["items"]
        except SystemExit as error:
            print(error, file=sys.stderr)
            time.sleep(3)
    sys.exit("Hub could not reach every keeper")


def wait_ready(hub):
    for _ in range(30):
        peers = hub("system/peers")["items"]
        if len(peers) == params["count"] and all(peer["ready"] for peer in peers):
            return
        time.sleep(2)
    sys.exit("Hub did not report all initialized peers ready")


SIGN = {"type": "arbitrary", "artifact": {"scheme": "ECDSA", "hash": "SHA256", "data64": "aGVsbG8="}}
KEY = {"keyId": "wizard-test", "algorithm": "SECP256K1", "authorities": ["arbitrary"]}


def sign_and_verify(hub):
    wait_ready(hub)
    result = hub("signatures", {"keyId": "wizard-test", "command": dict(SIGN, authorityId="arbitrary")})
    verified = hub("signatures/verify", {"keyId": "wizard-test", "command": SIGN,
                                         "signature64": result["signature64"]})
    if not verified["valid"]:
        sys.exit("Keeper signature did not verify")


def expect_denied(token, path, body, what):
    status = refused(HUB + "/v1/" + path, token, body)
    if status != 403:
        sys.exit(f"Keepers let {what}: HTTP {status}")


def exercise():
    credentials = params.get("credentials") or provision()
    token = call(SSO + "/realms/tkeeper" + TOKEN, form=credentials)["access_token"]

    def hub(path, data=None):
        return call(HUB + "/v1/" + path, token, data)

    peers = list_peers(hub)
    if len(peers) != params["count"]:
        sys.exit("Hub returned the wrong number of peers")
    result = {"credentials": credentials}

    for peer in params.get("refuseInit", []):
        expect_denied(token, f"system/initialize?peerId=demo-{peer}", {"pgp": params["pgp"]},
                      f"another organization initialize demo-{peer}")
    for peer, shares in params.get("refuseUnseal", {}).items():
        expect_denied(token, f"system/unseal?peerId=demo-{peer}", {"payload64": shares[0]},
                      f"another organization unseal demo-{peer}")

    if "pgp" in params:
        ids = params.get("initialize", range(1, len(peers) + 1))
        result["shares"] = {str(i): hub(f"system/initialize?peerId=demo-{i}", {"pgp": params["pgp"]})["shares64"]
                            for i in ids}
        if "initialize" in params:
            return result
        wait_ready(hub)
        hub("keys", KEY)
        sign_and_verify(hub)
        return result

    for peer, shares in params.get("unseal", {}).items():
        for progress, share in enumerate(shares, 1):
            unsealed = hub(f"system/unseal?peerId=demo-{peer}", {"payload64": share})
            if unsealed["ready"] != (progress == 2):
                sys.exit("Keeper did not enforce 2-of-3 unseal")

    if params.get("sign") is False:
        return result
    if params.get("createKey"):
        wait_ready(hub)
        hub("keys", KEY)
    if params.get("limited"):
        wait_ready(hub)
        expect_denied(token, "keys", dict(KEY, keyId="wizard-denied"), "a limited issuer create a key")
        expect_denied(token, "signatures", {"keyId": "wizard-test", "command": dict(SIGN, authorityId="arbitrary")},
                      "a limited issuer start a signature")
        return result
    sign_and_verify(hub)
    return result


print(json.dumps(exercise()))
