# Install and maintain TKeeper

Start from the [example for your setup](../README.md#choose-a-setup). Keep the complete values file: every upgrade needs it. Keep passwords, private keys and unseal shares out of it.

## Plan

- **Quorum.** The setup fixes it: solo signs with its one peer, cluster with any two of three, federation with any three of four. Creating keys and some maintenance need all peers. A solo peer holds the whole key and stops signing while it is down.
- **Custodians.** By default each restarted peer needs two of three custodians to unseal it (`seal.shamir`). Give every custodian their own OpenPGP encryption key and check they can decrypt a test message before you initialize.
- **Hosts.** Pick permanent names for Hub (`hub.host`) and, in federation, the registry (`hub.oci.host`). Passkeys and authority references are bound to them. For an automatic certificate, use names under your company's public domain, such as `hub.acme.com`, even when Hub stays inside the company network.

## Prepare the cluster

### Nodes

Run peers on a pool of regular, on-demand Linux workers that are not upgraded or recycled automatically. Label and taint the pool, then set `scheduling.dedicatedPool.nodeSelector` and its tolerations to match. You need one node per local peer, plus room for Hub, Keycloak and PostgreSQL. Set `scheduling.zoneSpread: required` only if the pool spans enough zones.

| Platform | Pool |
| --- | --- |
| [EKS](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-update-behavior.html) | Managed on-demand nodes with the EBS CSI driver. Not Auto Mode. With Karpenter, plan for node expiry. |
| [GKE Standard](https://cloud.google.com/kubernetes-engine/docs/concepts/maintenance-windows-and-exclusions) | Regular nodes with the Persistent Disk CSI driver and a maintenance exclusion. Not Autopilot or Spot. |
| [AKS](https://learn.microsoft.com/azure/aks/planned-maintenance) | A regular user pool with the Azure Disk CSI driver. Agree OS patching and drain timeouts with custodians. |
| [OKE](https://docs.oracle.com/en-us/iaas/Content/ContEng/Tasks/contengbestpractices_topic-Cluster-Management-best-practices.htm) | Non-preemptible managed nodes with the Block Volume CSI driver. Keep spare capacity in each volume's availability domain. |

### Storage

Peers need an encrypted StorageClass with `reclaimPolicy: Retain` and `volumeBindingMode: WaitForFirstConsumer`. Set `storage.className` to it; bundled PostgreSQL uses the same class unless you set `postgres.storage.className`. Test restoring a snapshot before you store real keys.

If you may create cluster-wide resources, the chart can create the class for you. Install the provider's CSI driver first.

```yaml
storage:
  className: acme-retain
  createFor: eks   # eks, gke, aks or oke
  size: 50Gi
postgres:
  storage:
    size: 50Gi
```

On OKE every claim, PostgreSQL included, needs at least 50Gi.

### Network

- Use a CNI that enforces NetworkPolicy.
- Set `networkPolicy.edge.from` to where your Gateway or Ingress controller runs, and `networkPolicy.egress.kubeApi` to your API server addresses (`kubectl get endpoints kubernetes -n default`). Replace the sample CIDRs.
- Check that every namespace can resolve and reach your identity provider and registry.

### Routing

- **Gateway API** (`edge.type: gateway`): an HTTPS listener for the Hub and Keycloak hosts that allows routes from the release namespace, with `HTTPRoute` and `BackendTLSPolicy` v1. For a Let's Encrypt `http` check, also a listener on port 80 that allows routes from the Gateway's own namespace.
- **Ingress** (`edge.type: ingress`): TLS, HTTPS to the pods and certificate verification, set through your controller's annotations.
- **Your own routes** (`edge.type: none`).

Pass through the Host and Authorization headers and don't buffer streaming responses.

To keep Hub inside your company network, give your controller's Service the platform's internal load balancer annotation and add the DNS records to your internal DNS:

| Platform | Annotation |
| --- | --- |
| EKS | `service.beta.kubernetes.io/aws-load-balancer-internal: "true"` |
| GKE | `networking.gke.io/load-balancer-type: Internal` |
| AKS | `service.beta.kubernetes.io/azure-load-balancer-internal: "true"` |
| OKE | `service.beta.kubernetes.io/oci-load-balancer-internal: "true"` |

On your own servers, give MetalLB or kube-vip addresses from the company network. Approvers, agents and services then reach Hub only from that network or its VPN.

### HTTPS certificate

People's browsers and passkeys need a certificate they trust for Hub, Keycloak and the registry. Choose who provides it with `edge.tls.mode`:

- **`letsencrypt`** (default): cert-manager gets one certificate for every public host from Let's Encrypt and renews it about a month before it expires. The private key is made in the cluster and never leaves it.
- **`own`**: you put your certificate, with its intermediate certificates, and its key into the TLS Secret: `edge.gateway.tlsSecretName` in the Gateway's namespace, or `edge.ingress.tlsSecretName`. Every approver's device must trust its authority, and you replace it before it expires.

For `letsencrypt`, install cert-manager with Gateway API support once per cluster:

```sh
helm install cert-manager oci://quay.io/jetstack/charts/cert-manager --version v1.21.3 -n cert-manager --create-namespace \
  --set crds.enabled=true --set config.apiVersion=controller.config.cert-manager.io/v1alpha1 \
  --set config.kind=ControllerConfiguration --set config.gatewayAPI.enabled=true
```

Let's Encrypt then checks that the names are yours (`edge.tls.letsencrypt.challenge`):

| Hub opens | `challenge` | What it needs |
| --- | --- | --- |
| From the internet | `http` | Public DNS records pointing to the Gateway, and port 80 open on it. Port 80 answers the check and redirects everything else to HTTPS. |
| Only inside the company network | `dns` | Names under your public domain (`hub.acme.com`, not `hub.acme.local`) and a credential that lets cert-manager add TXT records to that domain's public zone. Hub's own records stay in internal DNS. |

For `dns`, set `edge.tls.letsencrypt.dns.provider` and put the credential in a Secret next to the certificate (the Gateway's namespace, or the release namespace with Ingress), named in `existingSecret`:

| `provider` | DNS hosted at | Secret keys | Without a Secret |
| --- | --- | --- | --- |
| `cloudflare` | Cloudflare | `api-token`: an API token that may edit DNS of that zone only | |
| `route53` | Amazon Route 53 | `access-key-id`, `secret-access-key`; also set `route53.region` and `route53.hostedZoneID` | EKS Pod Identity for cert-manager |
| `azuredns` | Azure DNS | `client-secret` of a service principal; also set `azuredns.tenantID` and `clientID` | AKS workload identity, with `azuredns.managedIdentityClientID` |
| `clouddns` | Google Cloud DNS | `key.json` of a service account; also set `clouddns.project` | GKE Workload Identity |
| `rfc2136` | Your own BIND, PowerDNS or Knot | `tsig-secret`; also set `rfc2136.nameserver` and `tsigKeyName` | |

Azure DNS also needs `azuredns.subscriptionID`, `resourceGroupName` and `hostedZoneName`. Without a Secret, cert-manager uses the cluster's cloud identity: start it with `--set config.issuerAmbientCredentials=true`, and keep that identity's DNS permissions to the one zone, because every Issuer in the cluster can use it. With another DNS provider, use your own certificate.

```yaml
edge:
  tls:
    mode: letsencrypt
    letsencrypt:
      email: pki@acme.com   # optional
      challenge: dns
      dns:
        provider: cloudflare
        existingSecret: acme-dns
```

To try the setup without Let's Encrypt's weekly limits, set `edge.tls.letsencrypt.server: staging` first: browsers don't trust those certificates. `server` also takes the directory URL of another ACME server, with its authority in `caBundle` if it is private. If the company's internal DNS also answers for the public domain, start cert-manager with `--set dns01RecursiveNameserversOnly=true --set dns01RecursiveNameservers=1.1.1.1:53\,8.8.8.8:53` so it checks its TXT records in public DNS.

## Sign-in

### Your own identity provider

List it in `auth.issuers`. Register `auth.hubClientId` as a public Authorization Code client with PKCE S256. Allow the Hub origin, the callbacks `/auth/callback` and `/auth/popup`, and the logout redirect `/auth/signed-out`. The issuer and audience must match the access tokens. Every issuer after the first needs its own `subjectPrefix` and a permission `limit`. In setup federation the other organization's issuer needs a `limit` too, even when it comes first. The [cluster example](../charts/tkeeper/examples/cluster-gke.yaml) combines Entra ID for people and Auth0 for agents.

### Bundled Keycloak

Set `keycloak.enabled: true` and `keycloak.host`. The admin console is not exposed: reach it with port-forward (in the local trial, http://localhost:8180/admin/). Get the temporary admin password:

```sh
kubectl get secret demo-keycloak-admin -n wizard -o jsonpath='{.data.password}' | base64 -d
```

1. Sign in as `admin`, create a permanent administrator with MFA and delete the temporary one.
2. In the `tkeeper` realm, create users and assign them roles of the **tkeeper** client.
3. Give `tkeeper.system.init` to whoever initializes peers and `tkeeper.system.unseal` to custodians. Grant everyone else only the [permissions](https://github.com/tkeeper-org/tkeeper/blob/v5.0.0-rc.1/docs/api-reference/permissions.md) they need.

The realm is imported once. Later changes are made in Keycloak.

### External database for Hub

Provide PostgreSQL 18 with `pg_trgm`. Set `hub.database.url` with `sslmode=verify-full` and `hub.database.existingSecret` to a Secret with `username` and `password`. For a private CA, set `trust.caBundle` and add `sslrootcert=/run/hub/trust/ca.pem` to the URL. Bundled Keycloak still uses bundled PostgreSQL.

## Install

Replace the example hosts, pool labels, storage class, network ranges and issuers. For federation, do the [federation steps](#federation) instead. Use a new release name and namespace, and don't pass `--wait`: peers stay unready until you initialize them. The first command checks the values against the cluster and changes nothing.

```sh
helm install acme oci://quay.io/tkeeper/charts/tkeeper --version 1.0.0-rc.1 -n tkeeper --create-namespace -f values.yaml --dry-run=server
helm install acme oci://quay.io/tkeeper/charts/tkeeper --version 1.0.0-rc.1 -n tkeeper --create-namespace -f values.yaml
kubectl rollout status -n tkeeper deploy/acme-hub --timeout=10m
kubectl wait --timeout=15m -n gateway-system certificate/acme-public --for=condition=Ready
helm test acme -n tkeeper --logs
```

The certificate wait is for `edge.tls.mode: letsencrypt`.

`helm test` checks each peer's node and zone, its volume and reclaim policy, certificates and seal state. It reads nodes and persistent volumes; if your administrator turns off `preflight.clusterRead`, check placement and reclaim policy by hand.

1. Copy each peer's verified fingerprint into `cluster.peers[].spkiSha256`, keep a copy elsewhere, and `helm upgrade` with the full values file.
2. In Hub, open **System**, check the peer IDs and quorum, and initialize each new peer once.
3. Hand the encrypted shares to their custodians and make a test signature.

If a peer that was initialized before comes up without its database, stop: that is a recovery incident, not a fresh install.

## Federation

Two organizations, A and B, each run one release with two peers in their own cluster: `party: a` installs peers 1 and 2, `party: b` installs peers 3 and 4. Signing needs three of the four, so neither organization signs alone. Both use the same edition, peer list, seal settings, issuers (same order and subject prefixes) and allowed registries. Each sets its own `party`, `auth.hubIssuer` and Hub hosts, and a `limit` on the other organization's issuer: its keepers check every request with their own limits. In the examples, A's people create keys and sign but cannot initialize, unseal or destroy anything on B's keepers, and B's people only read public keys and verify on A's. Widen or narrow these limits to fit how the organizations split the work.

1. Agree on a boot token (Secret key `token`) and registry credentials (`username`, `password`) over a secure channel. Both organizations create both Secrets in their namespace.
2. Connect the organizations over private networking. Allow port 9090 between peers and port 8080 from the other organization's Hub, in both the load balancers and the NetworkPolicies. Put routable DNS names in `extraSans`, `internalUrl` and `publicUrl`.
3. Both organizations install. Each peer publishes its certificate and waits for the others. Export it with the commands in the install notes and confirm every fingerprint with the other organization over a separate channel.
4. Fill in each remote peer's `certificate` and `spkiSha256`, upgrade both releases, then run `helm test`.
5. Each organization initializes its own two peers in its own Hub with its own custodians. Then create a key and make a test signature.

## Maintenance

Before any change, confirm quorum, that custodians are available and that backups are recent: peer volumes, Hub database, Keycloak data, shared Secrets and registry artifacts. Keep backups in separate trust domains.

1. Preview, then apply. `--version` is the chart version you run, or the one you move to:
   ```sh
   helm upgrade acme oci://quay.io/tkeeper/charts/tkeeper --version 1.0.0-rc.1 -n tkeeper -f values.yaml --dry-run=server
   helm upgrade acme oci://quay.io/tkeeper/charts/tkeeper --version 1.0.0-rc.1 -n tkeeper -f values.yaml
   ```
   Don't use `--force`, uninstall and reinstall, delete the namespace or run pod reloaders. The release, namespace, cluster name, peer IDs, quorum, storage, edition and hosts can't change in place.
2. Running peers keep running after an upgrade. `helm test` lists peers on an outdated template. Replace a peer only when the change has to take effect.
3. Replace **one peer at a time**: `kubectl delete pod acme-1-0 -n tkeeper`. Confirm it kept its volume and fingerprint, have custodians unseal it in Hub, and check readiness and a test signature before the next one.
4. To drain a node, cordon it and make sure a replacement node exists in the same zone first.
5. Before a version upgrade, try it on restored copies. `helm rollback` does not undo database migrations.

If a share is damaged but the peer's identity and database are intact, follow the [Keeper recovery procedure](https://github.com/tkeeper-org/tkeeper/blob/v5.0.0-rc.1/docs/deployment/backup-and-recovery.md): stop traffic, list the target and helper peers in `recoveryPeers`, upgrade and replace those pods. Afterwards clear the list, upgrade and replace them again, and check they run the normal edition before restoring traffic.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Peer is Pending | `kubectl describe pod`: pool labels, taints, free CPU, volume zone and claim binding. |
| Setup waits for Secrets | `kubectl logs -n tkeeper -l app.kubernetes.io/component=setup`. Restore missing Secrets from backup. |
| Peer stuck in init | `kubectl logs -n <namespace> <pod> -c identity`, or `-c wait-keycloak`. Check certificates, realm import, DNS and NetworkPolicies. |
| Wrong pin or missing key | Stop. Check the original volume, snapshot and recorded fingerprint. Never change the pin just to clear the error. |
| Browser warns about the certificate | `kubectl describe certificate acme-public -n gateway-system`, then `kubectl describe challenges -n gateway-system`: DNS records, port 80 or the DNS credential. |
| Running but not ready | Open **System** in Hub. A restarted peer is sealed until custodians unseal it: `/readyz` returns 503, `/healthz` 204. |
