# TKeeper Wizard

A Helm chart that installs TKeeper on Kubernetes: Keeper peers, Hub, and optionally Keycloak and PostgreSQL. People and agents reach the keys only through Hub.

## Choose a setup

| Who controls signing | Setup | Start with |
| --- | --- | --- |
| One operator, one copy of each key | `solo` | [solo.yaml](charts/tkeeper/examples/solo.yaml) |
| One organization, two of three peers on separate nodes | `cluster` | [cluster-gke.yaml](charts/tkeeper/examples/cluster-gke.yaml) |
| Independent organizations, none able to sign alone | `federation` | [party A](charts/tkeeper/examples/federation-a.yaml), [B](charts/tkeeper/examples/federation-b.yaml), [C](charts/tkeeper/examples/federation-c.yaml) |

## Choose an edition

| `edition` | For |
| --- | --- |
| `ai` | Agent actions, AP2 and Mastercard Verifiable Intent |
| `digital-assets` | Bitcoin, EVM, Solana, Stellar, Tron and XRP |
| `agentic-finance` | Agent payments and digital assets together |
| `pki` | X.509 issuance, ECC and ML-DSA |

## Try it locally

You need a disposable cluster with dynamic storage. One node is enough. Use test keys only.

```sh
helm install demo charts/tkeeper -n wizard --create-namespace -f charts/tkeeper/examples/evaluation.yaml
kubectl rollout status -n wizard deploy/demo-hub --timeout=10m
helm test demo -n wizard --logs
```

Keep each of these running in its own terminal:

```sh
kubectl port-forward -n wizard deploy/demo-hub 4174:4174
kubectl port-forward -n wizard deploy/demo-keycloak 8180:8080
```

[Create a Keycloak user](docs/kubernetes.md#sign-in), open [Hub](http://localhost:4174) and go to **System** to initialize the peers.

## Install with real keys

Follow [Install and maintain TKeeper](docs/kubernetes.md). Every setting is described in [values.yaml](charts/tkeeper/values.yaml).
