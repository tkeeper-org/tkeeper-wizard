"""Wait for the bundled database or the imported Keycloak realm."""

import json
import socket
import ssl
import sys
import time
import urllib.request


def check(target):
    if target.startswith("https://"):
        context = ssl.create_default_context(cafile="/etc/tkeeper/services/keycloak.crt")
        with urllib.request.urlopen(target, context=context, timeout=5) as response:
            return bool(json.load(response).get("keys"))
    with socket.create_connection((target, 5432), timeout=5):
        return True


target = sys.argv[1]
for attempt in range(120):
    try:
        if check(target):
            break
    except (OSError, ValueError) as error:
        if attempt % 10 == 0:
            print("Waiting for %s: %s" % (target, error), flush=True)
    time.sleep(3)
else:
    sys.exit("Service unavailable: " + target)
