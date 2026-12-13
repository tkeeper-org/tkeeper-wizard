# Install and maintain TKeeper

Start from the [example for your signing model](../README.md). Keep a copy of the complete values file for upgrades. Keep passwords, private keys and unseal shares out of that file.

## Plan the deployment

- **Signing quorum.** With three peers and `cluster.threshold: 2`, two healthy peers can sign. Key creation and some maintenance operations require all peers. A solo peer holds the entire key and stops serving during maintenance.
- **Custodians.** The default `seal.shamir` split requires two of three custodians to unseal **each** restarted peer. Prepare a different OpenPGP encryption key for each custodian. Check that the custodians can decrypt a test message before initialization.
- **Placement.** Reserve a pool of regular Linux workers. Set `scheduling.dedicatedPool.nodeSelector` and tolerations to match the pool. Provide one node per local peer, plus capacity for the other services. Use `zoneSpread: required` only with enough eligible zones and a cluster that admits zone anti-affinity.
- **Storage.** Create an encrypted CSI StorageClass with `reclaimPolicy: Retain` and delayed binding (`WaitForFirstConsumer`) for zonal disks. Set `storage.className` to its name. Bundled PostgreSQL inherits that class unless you set `postgres.storage.className`. Keep replacement capacity in each volume's zone. Test snapshot restore before storing keys.
- **Routing.** Choose permanent names for Hub (passkeys) and the registry (authority references). For Gateway API, provide an HTTPS listener, allowed route namespaces, `HTTPRoute` and `BackendTLSPolicy` v1 support. For Ingress, configure TLS, upstream HTTPS and certificate verification with your controller. Preserve the Hub Host header, Authorization and streaming responses. With `edge.type: none`, provide the routes yourself.
- **Network.** Use a CNI that enforces NetworkPolicy. Restrict `networkPolicy.edge.from` to the gateway and `networkPolicy.egress.kubeApi` to the API service and control-plane addresses your CNI uses. Replace the sample CIDRs. Check DNS, issuer discovery, JWKS and registry connectivity from each namespace.

### Create a storage class

If you can create cluster-wide resources, set a new class name and one provider. Leave `storage.createFor` empty to use an existing class. Install the provider's CSI driver first.

```yaml
storage:
  className: acme-retain
  createFor: eks
  size: 50Gi
postgres:
  storage:
    size: 50Gi
```

The chart creates a retained class with delayed binding. Select [`eks` for EBS gp3](https://docs.aws.amazon.com/eks/latest/userguide/ebs-csi.html), [`gke` for balanced Persistent Disk](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/persistent-volumes/gce-pd-csi-driver), [`aks` for Premium SSD](https://learn.microsoft.com/en-us/azure/aks/azure-disk-volume) or [`oke` for Block Volume](https://docs.oracle.com/en-us/iaas/Content/ContEng/Concepts/contengprerequisites.htm). For OKE request at least 50Gi for each claim, including PostgreSQL.

### Managed node pools

| Platform | Before placing peers |
| --- | --- |
| [EKS](https://docs.aws.amazon.com/eks/latest/userguide/managed-node-update-behavior.html) | Use on-demand managed nodes and EBS CSI. Keep peers off Auto Mode. Avoid forced updates. If using Karpenter, plan for expiry and disruption deadlines. |
| [GKE Standard](https://cloud.google.com/kubernetes-engine/docs/concepts/maintenance-windows-and-exclusions) | Use regular workers with Persistent Disk CSI. Schedule node updates with maintenance windows and exclusions. Avoid Autopilot and Spot for custodial workloads. |
| [AKS](https://learn.microsoft.com/azure/aks/planned-maintenance) | Use a regular user pool and Azure Disk CSI. Coordinate node OS patching, surge capacity and drain timeouts with custodians. |
| [OKE](https://docs.oracle.com/en-us/iaas/Content/ContEng/Tasks/contengbestpractices_topic-Cluster-Management-best-practices.htm) | Use non-preemptible managed nodes and Block Volume CSI. Plan node cycling and reserve capacity in the volume's availability domain. |

The chart excludes known spot labels and EKS Auto Mode. A disruption budget can block a voluntary eviction. It cannot stop node failure, forced upgrades, direct deletion or a container crash. Floci runs k3s with local storage. Verify your provider's actual disk retention, maintenance policy, network rules and gateway on a staging installation.

## Give users access

For an external provider, set `auth.issuers`. Register `auth.hubClientId` as a public Authorization Code client with PKCE S256. Allow the Hub origin, callbacks `/auth/callback` and `/auth/popup`, and logout redirect `/auth/signed-out`. Match the configured issuer and audience to the access token. Set a distinct subject prefix and permission limit for every additional issuer. The [cluster example](../charts/tkeeper/examples/cluster-gke.yaml) combines Entra and Auth0.

For bundled Keycloak, enable `keycloak.enabled` and set `keycloak.host`. The [local trial](../README.md#try-it-locally) uses http://localhost:8180/admin/ and the following temporary admin password.

```sh
kubectl get secret demo-keycloak-admin -n wizard -o jsonpath='{.data.password}' | base64 -d
```

Sign in as `admin`. Create a permanent administrator with MFA and remove the temporary administrator. In the `tkeeper` realm, create users and assign client roles under the **tkeeper** client. Grant `tkeeper.system.init` to the initializer and `tkeeper.system.unseal` to custodians. Assign only the [permissions](https://github.com/tkeeper-org/tkeeper/blob/v5.0.0-rc.1/docs/api-reference/permissions.md) each user needs. The initial realm imports once. Manage subsequent changes in Keycloak.

For a separate Hub database, provide PostgreSQL 18 with `pg_trgm`, `hub.database.url` with `sslmode=verify-full` and a Secret named by `hub.database.existingSecret` containing `username` and `password`. For a private CA, set `trust.caBundle` and include `sslrootcert=/run/hub/trust/ca.pem` in the URL. Bundled Keycloak still needs its own bundled PostgreSQL. With Keycloak enabled, that server accepts X25519 as well as X25519MLKEM768 over TLS 1.3.

## Install

Replace the example hosts, pool labels, storage class, network ranges and issuer details. For federation, complete the [party setup](#federation) first. Use a fresh release name and namespace. Skip Helm's readiness wait because initialization happens after deployment.

```sh
helm lint charts/tkeeper -f values.yaml --strict
helm install acme charts/tkeeper -n tkeeper --create-namespace -f values.yaml
kubectl rollout status -n tkeeper deploy/acme-hub --timeout=10m
helm test acme -n tkeeper --logs
```

Check the node and zone of each peer, the volume bindings, certificates and seal states. The test needs permission to read nodes and persistent volumes. If your administrator disables `preflight.clusterRead`, have them verify placement and the actual PV reclaim policy separately.

Record each verified fingerprint in `cluster.peers[].spkiSha256`. Keep an independent copy. Apply the full updated values file with `helm upgrade`. Open **System** in Hub, confirm peer IDs and quorum, then initialize each new peer once. Distribute the encrypted shares to their custodians and confirm a test signature. A missing database on a previously initialized peer is a recovery incident. Stop and restore the original state.

## Federation

Use one release per party in a separate cluster. Agree on the same edition, peer IDs, URLs, threshold, seal settings, issuer order, permission limits and allowed registries. Set `localPeers`, `auth.hubIssuer` and Hub hosts per party. Each party must control fewer peers than the signing threshold.

1. Securely distribute a common boot token (Secret key `token`) and registry credentials (`username`, `password`). Create the referenced Secrets in each participant namespace.
2. Connect parties over private networking. Restrict both load balancers and NetworkPolicies to the other parties. Allow the internal port 9090 between Keepers and port 8080 from authorized Hubs. Use routable DNS names in `extraSans`, `internalUrl` and `publicUrl`. Check the source IPs the CNI sees after load balancing.
3. Install all parties. Each publishes its local certificate and waits for remote certificates. Follow the install notes to export the certificate. Verify each SPKI fingerprint over an independent channel.
4. Fill in the remote `certificate` and `spkiSha256` values and upgrade every release. Wait for all peers before running the install checks and initializing. Keep external issuer and registry names reachable from every party.

## Maintenance

1. Confirm quorum, custodian availability and recent recoverable backups. Protect each peer's volume, TLS identity, seal shares, Hub database, Keycloak data, shared Secrets and registry artifacts. Keep backups in separate trust domains.
2. Run `helm upgrade acme charts/tkeeper -n tkeeper -f values.yaml --dry-run=server`. Review the changes, then repeat without the dry run. Avoid force, uninstall/reinstall, namespace deletion and automated pod reloaders. Keep the release, namespace, cluster name, peer mapping, quorum, storage, edition and permanent hosts stable. Changes to these need a migration.
3. Keeper uses `OnDelete`. Existing processes continue running. Check `helm test` for pending templates. Replace a pod only when the change must take effect. For a node drain, arrange a replacement in the same zone and cordon the old node first.
4. Replace **one peer at a time**. For example, run `kubectl delete pod acme-1-0 -n tkeeper-1` for the first peer of the GKE example. Confirm the original volume and fingerprint. Have custodians unseal the peer in Hub. Verify readiness, quorum and a test signature before moving on.
5. For a version change, verify mixed-version compatibility on restored copies first. Plan downtime if it is unknown. A Helm rollback does not revert database migrations. For a v4 migration, preserve pre-upgrade snapshots and seal material, check removed features such as ECIES, and rehearse a separate migration. A legacy release without an installation record cannot upgrade directly.

For a damaged share with an intact identity and database, follow the [Keeper recovery procedure](https://github.com/tkeeper-org/tkeeper/blob/v5.0.0-rc.1/docs/deployment/backup-and-recovery.md). Stop traffic, list the local target and helpers under `recoveryPeers`, upgrade and replace participating pods. After verification, clear the list, upgrade and replace the same pods with their normal edition. Confirm their running images before restoring traffic.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Pending peer | Inspect pod events, pool labels, taints, free CPU, disk zone and claim binding. |
| Waiting for Secrets | Read `kubectl logs -n tkeeper -l app.kubernetes.io/component=setup`. Restore missing credentials from backup. |
| Waiting in init | Read `kubectl logs -n <namespace> <pod> -c identity` or `-c wait-keycloak`. Check peer certificates, realm import, DNS and network rules. |
| Wrong pin or missing key | Stop the rollout. Verify the original PVC, snapshot and recorded pin. Never change the pin just to clear the error. |
| Running but unready | Check **System** in Hub. A restarted Keeper needs its original shares. A sealed Keeper returns 503 on `/readyz` and 204 on `/healthz`. |
