# TKeeper Wizard

Install Keeper and Hub on Kubernetes with Helm. Choose who controls signing, then pick the features you need. The chart pins Keeper `5.0.0-rc.1`, both Hub images `0.2.0-rc.2` and the official Keycloak `26.8.2` by digest. Keeper and Hub are release candidates.

| Signing model | Start with |
| --- | --- |
| One operator, one copy of each key | [Solo](charts/tkeeper/examples/solo.yaml) |
| One organization, two of three peers on separate nodes | [Cluster](charts/tkeeper/examples/cluster-gke.yaml) |
| Independent organizations, each below the signing threshold | [Federation A](charts/tkeeper/examples/federation-a.yaml), [B](charts/tkeeper/examples/federation-b.yaml), [C](charts/tkeeper/examples/federation-c.yaml) |

| Set `edition` to | Use it for |
| --- | --- |
| `ai` | Agent actions, AP2 and Mastercard Verifiable Intent |
| `digital-assets` | Bitcoin, EVM, Solana, Stellar, Tron and XRP |
| `agentic-finance` | Agent payments and digital assets together |
| `pki` | X.509 issuance, ECC and ML-DSA |

## Try it locally

Use a disposable cluster with dynamic storage. This example runs three peers, Hub, Keycloak and PostgreSQL on as few as one node. Use test keys only.

```sh
helm install demo charts/tkeeper -n wizard --create-namespace -f charts/tkeeper/examples/evaluation.yaml
kubectl rollout status -n wizard deploy/demo-hub --timeout=10m
helm test demo -n wizard --logs
```

Open two terminals and keep one command running in each.

```sh
kubectl port-forward -n wizard deploy/demo-hub 4174:4174
kubectl port-forward -n wizard deploy/demo-keycloak 8180:8080
```

[Create a Keycloak user](docs/kubernetes.md#give-users-access), then open [Hub](http://localhost:4174) and select **System**. A new peer stays unready until initialization. After a restart, custodians must unseal it with the original shares.

For real keys, [prepare the cluster, install and plan maintenance](docs/kubernetes.md). See [all settings](charts/tkeeper/values.yaml) and the [values schema](charts/tkeeper/values.schema.json).
