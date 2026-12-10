# Architecture

This page explains what runs where, and how a change in this repository
reaches the cluster.

## Components

| Layer | What | Namespace |
|---|---|---|
| Application | Istio Bookinfo: `productpage`, `details`, `reviews` (v1, v2, v3), `ratings` | `default` |
| Delivery | ArgoCD Application `bookinfo`, auto-sync with prune and self-heal | `argocd` |
| Service mesh | Istio 1.32.0, `demo` profile, sidecar injection toggled per namespace | `istio-system` |
| Observability | kube-prometheus-stack (Prometheus, Grafana) and Jaeger | `monitoring` |
| Load generation | One Locust pod per run, sidecar injection disabled | `loadtest` |

## Request path

```
Locust pod (loadtest ns, no sidecar)
   |
   |  HTTP GET /productpage
   v
productpage.default.svc.cluster.local:9080
   |-- details:9080
   `-- reviews:9080 (v1 | v2 | v3)
          `-- ratings:9080 (v2 and v3 only)
```

With `istio-injection=disabled` every hop goes through kube-proxy, which
picks a backend endpoint at random. With `istio-injection=enabled` each
Bookinfo pod gets an Envoy sidecar, and Envoy chooses the upstream endpoint
using its own load-balancing policy (least-request by default). This switch
is the only independent variable in the experiment.

The load generator runs inside the cluster, so the measured latency does
not include the path from a laptop or `kubectl port-forward`.

## GitOps flow

```
git push to main  -->  ArgoCD polls the repo  -->  kubectl apply (in effect)  -->  default namespace
                               ^                                                      |
                               `------------------ self-heal on drift ----------------'
```

The Application in [`replication/argocd/application.yaml`](../replication/argocd/application.yaml)
points at this repository with `path: .` and `targetRevision: HEAD`. It uses
a plain directory source without `recurse`, so ArgoCD only reads YAML and JSON
files in the **repository root**. In practice that means only
[`bookinfo.yaml`](../bookinfo.yaml) is synced.

Everything under `replication/`, `docs/` and `.github/` sits in
subdirectories and is never applied by ArgoCD. Keep it that way: a new
`*.yaml` file placed in the repository root would be deployed on the next
sync.

## Why the experiment deletes pods instead of restarting deployments

`kubectl rollout restart` writes a `restartedAt` annotation into the
Deployment's pod template. ArgoCD sees that as drift from Git and, with
self-heal on, may revert it part-way through a measurement. Deleting the
pods leaves the declared manifests untouched, so the desired state in Git
and the live state stay in agreement while the new pods pick up (or drop)
the sidecar.
