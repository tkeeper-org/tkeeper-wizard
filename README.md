# TKeeper Wizard

A Helm chart that installs TKeeper on Kubernetes: Keeper peers, Hub, and optionally Keycloak and PostgreSQL. People and agents reach the keys only through Hub.

## Install from a deployment package

You can access the interactive wizard at [https://tkeeper.org/deploy](https://tkeeper.org/deploy).

Extract the ZIP from the wizard and open a terminal in that folder. Review `checklist.md` and check which cloud account you are using.

```sh
bash commands.sh check
bash commands.sh install
```

The first command checks the tools, target cluster and chart values without installing anything. The second asks you to confirm the cluster, then runs the installation. It pauses for DNS changes and, in a federation, for the other organization's credentials and certificates.

If a step fails, check what it changed before retrying. Run `bash commands.sh install` in the same folder to resume at that step. Keep the folder private. It contains your configuration and the local progress file.

Use `bash commands.sh list` to see the plan. Run `bash commands.sh N` for one numbered command without advancing the installer. Optional steps, port forwards and maintenance operations always run separately.

## Choose a setup

| Who controls signing | Setup | Signs with | Start with |
| --- | --- | --- | --- |
| One operator, one copy of each key | `solo` | 1 of 1 | [solo.yaml](charts/tkeeper/examples/solo.yaml) |
| One organization, peers on separate nodes | `cluster` | 2 of 3 | [cluster-gke.yaml](charts/tkeeper/examples/cluster-gke.yaml) |
| Two organizations with two peers each, neither able to sign alone | `federation` | 3 of 4 | [organization A](charts/tkeeper/examples/federation-a.yaml), [B](charts/tkeeper/examples/federation-b.yaml) |

## Choose an edition

| `edition` | For |
| --- | --- |
| `ai` | Agent actions, AP2 and Mastercard Verifiable Intent |
| `digital-assets` | Bitcoin, EVM, Solana, Stellar, Tron and XRP |
| `agentic-finance` | Agent payments and digital assets together |
| `pki` | X.509 issuance |

Every edition holds ECC and ML-DSA keys.

## Try it locally

You need a disposable cluster with dynamic storage. One node is enough. Use test keys only.

Run these commands in an empty directory. Helm downloads the latest stable chart and installs it with the included evaluation settings.

```sh
helm pull oci://quay.io/tkeeper/charts/tkeeper --untar
helm install demo ./tkeeper -n wizard --create-namespace -f ./tkeeper/examples/evaluation.yaml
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

Follow [Install and maintain TKeeper](docs/kubernetes.md). Hub's HTTPS certificate comes from Let's Encrypt and renews itself, or you [bring your own](docs/kubernetes.md#https-certificate). Every setting is described in [values.yaml](charts/tkeeper/values.yaml).
