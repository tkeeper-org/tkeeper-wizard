# Kubernetes

The [`charts/tkeeper`](../charts/tkeeper) Helm chart deploys a threshold cluster or a mono keeper. Each peer gets its own StatefulSet, ServiceAccount, volume, identity, and NetworkPolicy. The chart generates peer identities, binds them with SPKI pins and keeps unsealed peers from being restarted by routine cluster maintenance.

## Requirements

- Kubernetes 1.27 or later and Helm 3 or later
- a CNI that enforces NetworkPolicy
- an identity provider that issues JWT access tokens with `tkeeper.*` permissions; see [Authentication and authorization](https://github.com/tkeeper-org/tkeeper/blob/main/docs/security-model/authentication-authorization.md#claims)
- an OCI registry for Edict authorities, when keys use OCI authorities
- a dedicated node pool without automatic node upgrades, in the `team` and `production` tiers

## Tiers

The chart refuses to render settings that the selected `tier` does not allow.

| Rule | `sandbox` | `team` | `production` |
| --- | --- | --- | --- |
| Single peer (mono) allowed | yes | no | no |
| Dedicated node pool (`scheduling.dedicatedPool`) | optional | required | required |
| Peers on different nodes (`scheduling.nodeSpread: required`) | optional | required | required |
| Spot and preemptible nodes excluded | default | required | required |
| Eviction protection (`disruption.*`) | default | required | required |
| NetworkPolicy | default | required | required |
| `seal.shamir.threshold` at least 2 | no | yes | yes |
| Image pinned by digest | no | no | required |
| Shared boot token in `bootToken.existingSecret` | no | no | required |
| Peers installed by one release | any | any | fewer than `cluster.threshold` |

The `production` rule on local peers keeps a quorum from forming inside one administrative domain. Install the other peers in other clusters or cloud accounts, run by other people. Everyone who can administer a cluster can control the peers running in it.

## Image profiles

`profile` selects the image tag `<appVersion>-<profile>`. Build profile images with the Docker selectors from [Build and features](https://github.com/tkeeper-org/tkeeper/blob/main/docs/deployment/build-and-features.md#selection-properties):

| Profile | Use | `keeper.docker.features` | `keeper.docker.platforms` |
| --- | --- | --- | --- |
| `core` | Identities, Edict policy, OCI authorities, MCP governance through Hub | none | `ecc,pqc` |
| `digital-assets` | Bitcoin, EVM, Tron, XRP, Solana, and XLM authorities | `digital-assets,ecies` | `ecc,pqc` |
| `payments` | AP2 and MC VI authorities | `agentic-payments` | `ecc` |
| `pki` | X.509 certificate authority | `x509` | `ecc` |

Set `image.repository`, `image.tag` and `image.digest` to use another registry or build.

## Install

1. Create the keeper node pool. Turn off automatic node upgrades for it:

   | Platform | Node pool setting |
   | --- | --- |
   | GKE Standard | node pool with `--no-enable-autoupgrade` and a maintenance exclusion with scope `no_minor_or_node_upgrades` |
   | EKS | managed node group with a pinned AMI; do not run node group updates with `--force` |
   | EKS with Karpenter | dedicated NodePool with `expireAfter: Never` and a pinned AMI |
   | AKS | dedicated node pool; cluster node OS upgrade channel `None` or a maintenance window |

   Label and taint the pool with `tkeeper.org/pool=keeper` and `tkeeper.org/dedicated=true:NoSchedule` or your own key. GKE Autopilot and EKS Auto Mode replace nodes on their own schedule and can't host `team` or `production` peers.

2. Use a storage class with `reclaimPolicy: Retain` for `storage.className`. The volume stores the peer's key shares, seal state, and identity.

3. Start from an example in `charts/tkeeper/examples` and install:

   ```bash
   helm install acme charts/tkeeper -n tkeeper --create-namespace -f values.yaml
   ```

4. Check placement and reachability:

   ```bash
   helm test acme -n tkeeper --logs
   ```

   The test prints each peer's node, zone, node pool, seal state, and SPKI pin. It fails when peers share a node outside the `sandbox` tier, run on spot capacity or EKS Auto Mode, or don't answer health checks. It warns about shared zones, Karpenter nodes, storage classes that delete volumes, and peers running an outdated pod template. Node and storage class checks need `preflight.clusterRead: true`.

5. Record the printed pins as `cluster.peers[].spkiSha256` and upgrade the release. A peer whose identity changes then refuses to start instead of joining with a new key.

6. Initialize and unseal each peer through its public Service. See [Initialization and unseal](https://github.com/tkeeper-org/tkeeper/blob/main/docs/deployment/initialization-and-unseal.md). Pass the custodians' PGP keys in `pgp` so that no plain unseal share leaves the keeper.

## Peer identity and trust

On every start, the `identity` init container:

1. creates an EC P-384 key and a self-signed certificate on the peer volume, once
2. renews the certificate with the same key when it is within 90 days of expiry or when the DNS names change. The SPKI pin stays the same
3. publishes the certificate and pin to the ConfigMap `<cluster>-<id>-identity`
4. waits for the certificates of all other peers and compares them with `cluster.peers[].spkiSha256` when set
5. writes a trust store with the other peers' certificates and `/run/tkeeper/runtime.conf` with TLS settings and `keeper.peers` pins

The private key stays on the peer volume. It isn't stored in a Secret. The peer ServiceAccount may patch only its own identity ConfigMap and read the identity ConfigMaps of the other local peers. The API token is mounted into the init container only and expires after 10 minutes.

The certificate serves the internal API with client authentication and, with `publicTls.mode: self`, the public API. With `publicTls.mode: secret`, the public API uses the `kubernetes.io/tls` Secret `<cluster>-<id>-public-tls` and reloads it every `publicTls.refreshEvery`. cert-manager can issue that Secret.

Clients of the public API trust the published certificates:

```bash
kubectl get configmap acme-1-identity -n tkeeper -o jsonpath='{.data.tls\.crt}'
```

## Peers in several clusters

Use the same values for `cluster.*`, `seal.*`, and `auth.*` in each cluster. Each cluster sets `localPeers` to the peers it runs.

1. Create the boot token Secret named by `bootToken.existingSecret`, with the same value, in every peer namespace of every cluster.
2. Expose each peer's internal API to the other clusters with `cluster.peers[].internal.service.type: LoadBalancer` and restrict `loadBalancerSourceRanges`. Add the external DNS name to `extraSans` and use it in `internalUrl`.
3. Allow the other clusters' egress addresses in `networkPolicy.internal.from` and their peer endpoints in `networkPolicy.egress.remotePeers`.
4. Install each cluster. Local peers wait in the init container until every remote peer's `certificate` is set.
5. Copy each published certificate and pin into `cluster.peers[].certificate` and `spkiSha256` in the shared values, then upgrade every cluster. The waiting init containers continue once the ConfigMap with remote certificates is updated.

## Restarts and node maintenance

A restarted peer comes back sealed and needs its custodians. The chart reduces restarts:

| Control | Effect |
| --- | --- |
| `updateStrategy: OnDelete` | `helm upgrade` doesn't restart peers. Restart one peer at a time by deleting its pod, then unseal it |
| PodDisruptionBudget `minAvailable: 1` | node drains wait for an unsealed peer instead of evicting it; a sealed peer can still be evicted |
| `cluster-autoscaler.kubernetes.io/safe-to-evict: "false"`, `karpenter.sh/do-not-disrupt: "true"` | autoscalers don't remove the peer's node |
| liveness on `/v1/keeper/system/health` | a sealed peer passes liveness and isn't restarted; readiness on `/v1/keeper/system/ready` reports the seal state |
| Guaranteed QoS and an optional PriorityClass | the peer isn't the first candidate for memory pressure eviction or preemption |
| node affinity against spot labels | peers don't run on reclaimable capacity |

The PodDisruptionBudget delays a GKE surge upgrade by up to one hour, after which GKE evicts the pod. EKS managed node group updates fail instead of evicting, unless forced. AKS stops the upgrade at the drain timeout. The maintenance exclusions and node pool settings from the install steps keep these upgrades from starting.

Kubernetes minor version end of support still forces node upgrades. Schedule them and OS patching of the keeper pool as maintenance. Upgrade one node at a time and unseal its peer before moving to the next node. With a quorum of unsealed peers on other nodes, signing continues during the window.

## Network

Each peer's NetworkPolicy allows:

- public API (8080) from `networkPolicy.public.from`, all namespaces by default, and from the `helm test` pod
- internal API (9090) from the other local peers and `networkPolicy.internal.from`
- egress to DNS, the other local peers, `networkPolicy.egress.remotePeers` and HTTPS to `networkPolicy.egress.httpsTo`

The default HTTPS egress excludes `169.254.169.254`, so a compromised peer can't read cloud instance credentials. The init container needs the Kubernetes API on port 443 or 6443, depending on the cluster.

## Troubleshooting

### A peer stays in `Init:0/1`

```bash
kubectl logs -n tkeeper acme-1-0 -c identity
```

`waiting for the certificate of peer N` means that peer hasn't published its certificate yet or, for a remote peer, `cluster.peers[N-1].certificate` is empty.

### `certificate of peer N has SPKI pin X, expected Y`

The certificate doesn't match the recorded pin. For a local peer, its volume stores a different identity than the one recorded for the cluster. Restore the original volume, or record the new pin after confirming the peer was replaced on purpose.

### `this peer's key has SPKI pin X, but cluster.peers[N].spkiSha256 expects Y`

The peer's own volume stores a different key than the recorded pin. Don't change the pin until you know why the volume changed.

### The keeper container fails with `Unknown flag`

`extraConfig` contains a setting that the image doesn't support. Optional module settings need the module in the image profile.
