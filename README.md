# tkeeper-wizard

Deployment for TKeeper: one Helm chart, `charts/tkeeper`, that installs keeper peers and Hub together.

The chart references only published images, pinned by digest. It does not build anything.

| Repository | Publishes |
| --- | --- |
| [tkeeper](https://github.com/tkeeper-org/tkeeper) | keeper images and SDK |
| tkeeper-hub | Hub image |
| tkeeper-wizard | this chart |

## Layout

- `charts/tkeeper/templates/keeper/`: keeper peers (identity, config, network, workload)
- `charts/tkeeper/templates/hub/`: Hub (not written yet)
- `charts/tkeeper/templates/validate.yaml`: tier rules (`sandbox`, `team`, `production`)
- `charts/tkeeper/templates/tests/`: `helm test` preflight
- `charts/tkeeper/files/`: peer init and preflight scripts
- `charts/tkeeper/examples/`: values for each tier
- `docs/kubernetes.md`: install guide

## Try it

```bash
helm template tkeeper charts/tkeeper -f charts/tkeeper/examples/sandbox.yaml
```

## Status

Draft. The chart has not run on a real cluster, keeper images are not published, and Hub templates are missing.
