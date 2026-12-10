# Environment setup

Step-by-step build of the environment used for the measurements. It follows
the configuration manual that accompanies the research report. Run the
sections in order.

> The EKS cluster costs money for as long as it exists. See
> [Teardown](#7-teardown) when you are done.

## 1. Prerequisites

| Tool | Purpose | Version used |
|---|---|---|
| AWS CLI | Authentication and EKS access | any recent v2 |
| eksctl | Cluster provisioning | any recent |
| kubectl | Cluster administration | client for EKS v1.37 |
| helm | Observability stack install | v3 |
| istioctl | Mesh install | 1.32.0 |
| Python | Analysis scripts | 3.10 or later |

The AWS account needs permission to create EKS clusters, EC2 instances, VPC
resources and IAM roles.

## 2. Provision the cluster

```bash
eksctl create cluster \
  --name bookinfo-gitops-cluster \
  --region eu-north-1 \
  --nodegroup-name workers \
  --node-type t3.medium \
  --nodes 3 \
  --managed

kubectl get nodes -o wide
```

Expect three `t3.medium` nodes in the Ready state.

## 3. Install ArgoCD and register the application

```bash
kubectl create namespace argocd
kubectl apply -n argocd \
  -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml

kubectl wait --for=condition=available --timeout=300s \
  -n argocd deployment/argocd-server

# Initial admin password for the UI
kubectl -n argocd get secret argocd-initial-admin-secret \
  -o jsonpath="{.data.password}" | base64 -d; echo
```

Register Bookinfo:

```bash
kubectl apply -f replication/argocd/application.yaml
```

`application.yaml` is an export of the live object, so it still carries a
`status:` block and server-set metadata. The API server ignores those on
create. The fields that matter are `spec.source`, `spec.destination` and
`spec.syncPolicy`. If you work from a fork, change `spec.source.repoURL` to
point at it.

After a minute or two the Application should report **Synced** and
**Healthy**, and the Bookinfo pods should be running in `default`.

## 4. Observability stack

```bash
kubectl create namespace monitoring

helm repo add prometheus-community \
  https://prometheus-community.github.io/helm-charts
helm repo add jaegertracing https://jaegertracing.github.io/helm-charts
helm repo update

helm install kube-prometheus-stack \
  prometheus-community/kube-prometheus-stack -n monitoring
helm install jaeger jaegertracing/jaeger -n monitoring

kubectl get pods -n monitoring
```

Grafana was used during the runs to check that neither the application pods
nor the load generator were CPU-constrained. Prometheus scrapes container
CPU and memory from cAdvisor, so this works even when `metrics-server` is
not available.

## 5. Istio

```bash
istioctl install --set profile=demo -y
istioctl version
```

Point Istio tracing at Jaeger (100% sampling):

```bash
kubectl apply -f replication/istio/mesh-config.yaml
```

Like `application.yaml`, `mesh-config.yaml` is an export of the live
`istio` ConfigMap. The settings that matter for this work are
`defaultConfig.tracing.sampling: 100.0` and the Zipkin address of the
Jaeger collector.

Check in Jaeger that `productpage.default` spans fan out to
`reviews.default` and `details.default` before taking any measurements.

## 6. Toggle the sidecar (independent variable)

```bash
# Treatment: sidecars injected
kubectl label namespace default istio-injection=enabled --overwrite

# Baseline: no sidecars
kubectl label namespace default istio-injection=disabled --overwrite
```

The label only affects new pods, so recycle them and check the container
count:

```bash
kubectl delete pods --all -n default
kubectl wait --for=condition=Ready pods --all -n default --timeout=420s
kubectl get pods -n default
# READY 2/2 when injection is enabled, 1/1 when disabled
```

`run_experiment.sh` does all of this for you. See
[load-test-method.md](load-test-method.md).

## 7. Teardown

```bash
eksctl delete cluster --name bookinfo-gitops-cluster --region eu-north-1

# Confirm no load balancers or volumes are left behind
aws elbv2 describe-load-balancers --region eu-north-1
aws ec2 describe-volumes --region eu-north-1 \
  --filters Name=status,Values=available
```
