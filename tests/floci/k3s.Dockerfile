ARG K3S_IMAGE=rancher/k3s:v1.37.2-k3s1
FROM ${K3S_IMAGE} AS gateway

# The Wizard installs Gateway API. Skip the bundled chart before k3s starts its Helm job.
RUN mkdir -p /var/lib/rancher/k3s/server/manifests \
    && touch /var/lib/rancher/k3s/server/manifests/gateway-api-crd.yaml.skip

FROM gateway AS oke

# Floci writes its credential files with umask 077 before invoking k3s.
# Leave the multicall aliases pointing straight to the binary.
RUN mkdir -p /opt/tkeeper-k3s \
    && mv /bin/k3s /opt/tkeeper-k3s/k3s \
    && for alias in /bin/*; do \
         if [ -L "$alias" ] && [ "$(readlink "$alias")" = k3s ]; then \
           ln -sf /opt/tkeeper-k3s/k3s "$alias" || exit 1; \
         fi; \
       done \
    && printf '%s\n' '#!/bin/sh' 'umask 022' 'exec /opt/tkeeper-k3s/k3s "$@"' > /bin/k3s \
    && chmod 0755 /bin/k3s
