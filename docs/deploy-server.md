# Deploying on a server

The stack runs on any Linux server with a public IP, 2 or more CPUs and 4 GB of
RAM or more. These steps use Ubuntu.

## Choosing the size

| Server | Deploy with | Model |
|---|---|---|
| 4+ CPUs, 8+ GB RAM | `OVERLAY=deploy/base` | Qwen2.5 1.5B, 2 CPUs per replica, up to 2 replicas |
| 2 CPUs, 4+ GB RAM | `OVERLAY=deploy/overlays/small` | Qwen2.5 0.5B, 1 CPU per replica, up to 2 replicas |

Oracle Cloud's Always Free tier offers an ARM VM (Ampere A1) that fits the small
overlay. The free allowance was reduced in August 2026 from 4 OCPUs / 24 GB to
2 OCPUs / 12 GB, so older tutorials quote the wrong size. Check the current limits
before creating the instance, and expect "Out of host capacity" errors when
creating it: retrying later or picking another availability domain usually works.

All images used here are published for both amd64 and arm64.

## 1. Open port 80

Two firewalls are in the way on Oracle Cloud:

1. In the console, add an ingress rule to the subnet's security list:
   source `0.0.0.0/0`, TCP, destination port 80.
2. On the VM, the Ubuntu image blocks everything except SSH:

```bash
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo netfilter-persistent save
```

On other providers, opening port 80 in the provider's firewall is enough.

## 2. Install k3s

```bash
curl -sfL https://get.k3s.io | sh -
mkdir -p ~/.kube
sudo cp /etc/rancher/k3s/k3s.yaml ~/.kube/config
sudo chown "$USER" ~/.kube/config
kubectl get nodes        # should show one node in state Ready
sudo apt-get install -y git make
```

k3s includes the Traefik ingress controller and a storage provisioner, which is
everything the manifests need.

## 3. Make the gateway image pullable

The CI workflow publishes the gateway image to
`ghcr.io/omar1538/llm-inference-serving/gateway` on every push to `main`. A new
package on GitHub is private by default. Open the package page on GitHub, go to
Package settings and change its visibility to public, otherwise the cluster
cannot pull it.

## 4. Deploy

```bash
git clone https://github.com/omar1538/llm-inference-serving.git
cd llm-inference-serving
make keda
make secrets
make deploy OVERLAY=deploy/overlays/small     # or deploy/base
make status
make key                                      # prints the API key
```

`make deploy` waits until the model is downloaded and loaded. The first run takes
a few minutes.

## 5. Use it from your own machine

```bash
curl http://<server-ip>/v1/chat/completions \
  -H "Authorization: Bearer <key>" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Say hello in five words."}],"max_tokens":32}'

LLM_API_KEY=<key> locust -f loadtest/ramp.py --host http://<server-ip> --headless
```

Run the load test from a different machine than the server. Otherwise the load
generator competes with the model for the same CPUs and the numbers mean nothing.

Grafana is not exposed publicly. Tunnel it over SSH:

```bash
ssh -L 3000:localhost:3000 ubuntu@<server-ip>
# then, on the server:
make grafana
```

and open http://localhost:3000 locally.

## Things to know

- The endpoint is plain HTTP. The API key is sent in clear text. Treat the key as
  low-value and rotate it (`kubectl -n llm-serving delete secret gateway-secrets`,
  `make secrets`, then restart the gateway), or put TLS in front before sharing
  the URL widely.
- `kubectl -n llm-serving get pods` shows `Pending`: the node has no CPU left for
  another replica. Use the small overlay or lower `maxReplicaCount`.
- `ImagePullBackOff` on the gateway: the GHCR package is still private (step 3).
- Pods run but cannot reach each other or DNS fails on Oracle's Ubuntu image: the
  image's default iptables rules are the usual cause. List them with
  `sudo iptables -L -n --line-numbers` and look for a REJECT rule ahead of the
  rules k3s added.
