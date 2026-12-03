# Istio Service Mesh Latency under GitOps — Replication Package

MSc research project, Ranjith Kanna Nepolean (25124862), National College of
Ireland, 2026. Supervisor: Sai Emani.

*The Impact of Istio Service Mesh on P99 Inter-Service Latency in GitOps
Deployed Kubernetes Microservices Under Increasing Load*

## Headline result

3 x t3.medium EKS nodes, 100/250/500 concurrent users, 3 repetitions per cell.
Enabling the Istio sidecar data plane:

| Metric | 100 users | 250 users | 500 users |
|---|---|---|---|
| Median | +37.0% | +35.0% | +33.8% |
| Mean | +16.1% | +19.0% | +27.4% |
| P95 | +28.1% | +28.6% | +35.3% |
| **P99** | **-66.3%** | **-67.4%** | **-50.1%** |
| Throughput | -11.9% | -9.6% | -10.7% |

Tail amplification (P99 / median) fell from 7.9x / 6.8x / 4.2x without the mesh
to 1.9x / 1.6x / 1.6x with it. The mesh makes the typical request slower and
the worst request far faster, most plausibly because Envoy's least-request load
balancing removes the stragglers that kube-proxy's random endpoint selection
produces under saturation.

## Layout

    bookinfo.yaml                    Bookinfo manifests, reconciled by ArgoCD
    replication/
      argocd/application.yaml        ArgoCD Application (auto-sync + self-heal)
      istio/mesh-config.yaml         Jaeger tracing config, 100% sampling
      load-testing/locustfile.py     Load profile + unrounded latency recorder
      load-testing/run_experiment.sh Drives the full 2 x 3 x 3 matrix
      analysis/analyse.py            Percentiles, significance tests, figures
      results/                       Raw samples, summaries, figures

## Reproducing

    eksctl create cluster --name bookinfo-gitops-cluster --region eu-north-1 \
      --node-type t3.medium --nodes 3 --managed
    kubectl create namespace argocd
    kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml
    kubectl apply -f replication/argocd/application.yaml
    kubectl create namespace monitoring
    helm install kube-prometheus-stack prometheus-community/kube-prometheus-stack -n monitoring
    helm install jaeger jaegertracing/jaeger -n monitoring
    kubectl apply -f replication/istio/mesh-config.yaml
    istioctl install --set profile=demo -y
    cd replication/load-testing && ./run_experiment.sh     # ~70 min, unattended
    python3 ../analysis/analyse.py --results ../../results

## Two traps worth knowing

**Do not drive load through `kubectl port-forward`.** It tunnels every request
through one user-space proxy on the client machine and becomes the bottleneck
before the application does. A pilot run that way reported a 46% throughput
cost for the mesh; measured from inside the cluster the figure is 10%. The
driver runs the generator as a pod in a `loadtest` namespace with injection
disabled, for exactly this reason.

**Locust rounds response times before computing percentiles** — nearest 10 ms
below 1 s, nearest 100 ms above. At these latencies that is an order of
magnitude coarser than the effect being measured, so `locustfile.py` registers
a request listener recording every unrounded sample, and `analyse.py`
recomputes all percentiles from those.

## Environment

| Component | Version |
|---|---|
| Kubernetes (EKS) | v1.37.1-eks-9adbfea |
| Nodes | 3 x t3.medium, eu-north-1, Amazon Linux 2023.12.20261118 |
| Container runtime | containerd 2.3.7 |
| Istio | 1.32.0, demo profile |
| ArgoCD | v3.6.3 |
| kube-prometheus-stack | 94.2.0 (operator v0.95.2) |
| Jaeger | chart 4.20.1, app 2.23.0 |
| Locust | 2.48.0, Python 3.14.10 |

## Licence

Bookinfo is distributed by the Istio project under Apache 2.0. Code here is
released under the same licence.
