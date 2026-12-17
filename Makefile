SHELL := /bin/bash

NS            := llm-serving
CLUSTER       ?= llm
KEDA_VERSION  ?= 2.21.0
# Kustomize directory to deploy: deploy/overlays/local (k3d on your machine),
# deploy/base (server with 4+ CPUs), deploy/overlays/small (2 CPUs).
OVERLAY       ?= deploy/overlays/local
# Where the API is reachable for `make smoke` and `make loadtest`.
HOST          ?= http://localhost:8080
PY            := .venv/bin/python

.DEFAULT_GOAL := help

.PHONY: help
help: ## Show this list
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

# --- development -------------------------------------------------------------

.venv: gateway/requirements-dev.txt loadtest/requirements.txt
	python3 -m venv .venv
	$(PY) -m pip install -q -r gateway/requirements-dev.txt -r loadtest/requirements.txt
	@touch .venv

.PHONY: test
test: .venv ## Run the gateway tests
	cd gateway && ../$(PY) -m pytest -q

.PHONY: lint
lint: .venv ## Lint and check formatting
	$(PY) -m ruff check .
	$(PY) -m ruff format --check .

# --- docker compose (no Kubernetes) -----------------------------------------

.PHONY: compose-up
compose-up: ## Start the stack with docker compose
	cd deploy/compose && { test -f .env || cp .env.example .env; } && docker compose up --build -d

.PHONY: compose-down
compose-down: ## Stop the docker compose stack
	cd deploy/compose && docker compose down

# --- kubernetes --------------------------------------------------------------

.PHONY: cluster
cluster: ## Create a local k3d cluster (API on localhost:8080)
	k3d cluster create $(CLUSTER) --port "8080:80@loadbalancer"

.PHONY: image
image: ## Build the gateway image and load it into the k3d cluster
	docker build -t llm-gateway:dev gateway
	k3d image import llm-gateway:dev -c $(CLUSTER)

.PHONY: keda
keda: ## Install KEDA (the autoscaler) into the cluster
	kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v$(KEDA_VERSION)/keda-$(KEDA_VERSION).yaml
	kubectl -n keda rollout status deploy/keda-operator --timeout=180s
	# The ScaledObject type must be usable before `make deploy` applies one.
	kubectl wait --for=condition=Established crd/scaledobjects.keda.sh --timeout=60s

.PHONY: secrets
secrets: ## Create the API key and the Grafana password (only if missing)
	kubectl create namespace $(NS) --dry-run=client -o yaml | kubectl apply -f -
	kubectl -n $(NS) get secret gateway-secrets >/dev/null 2>&1 || \
		kubectl -n $(NS) create secret generic gateway-secrets --from-literal=api-keys=$$(openssl rand -hex 24)
	kubectl -n $(NS) get secret grafana-secrets >/dev/null 2>&1 || \
		kubectl -n $(NS) create secret generic grafana-secrets --from-literal=admin-password=$$(openssl rand -hex 12)

.PHONY: deploy
deploy: ## Deploy to the cluster (OVERLAY=deploy/base for a real server)
	kubectl apply -k $(OVERLAY)
	kubectl -n $(NS) rollout status deploy/llama --timeout=900s
	kubectl -n $(NS) rollout status deploy/gateway --timeout=180s

.PHONY: status
status: ## Show pods, autoscaler state and ingress
	kubectl -n $(NS) get pods,scaledobject,hpa,ingress

.PHONY: watch
watch: ## Watch replicas change during a load test
	kubectl -n $(NS) get hpa,pods -w

.PHONY: key
key: ## Print the API key
	@kubectl -n $(NS) get secret gateway-secrets -o jsonpath='{.data.api-keys}' | base64 -d; echo

.PHONY: grafana
grafana: ## Open Grafana on http://localhost:3000 (user admin)
	@echo "password: $$(kubectl -n $(NS) get secret grafana-secrets -o jsonpath='{.data.admin-password}' | base64 -d)"
	kubectl -n $(NS) port-forward svc/grafana 3000:3000

.PHONY: prometheus
prometheus: ## Open Prometheus on http://localhost:9090
	kubectl -n $(NS) port-forward svc/prometheus 9090:9090

.PHONY: smoke
smoke: ## Send one request through the public endpoint
	curl -sS $(HOST)/v1/chat/completions \
		-H "Authorization: Bearer $$($(MAKE) -s key)" -H "Content-Type: application/json" \
		-d '{"messages":[{"role":"user","content":"Say hello in five words."}],"max_tokens":32}'; echo

.PHONY: loadtest
loadtest: .venv ## Run the stepped load test (prints a summary, writes CSVs)
	mkdir -p loadtest/results
	LLM_API_KEY=$$($(MAKE) -s key) .venv/bin/locust -f loadtest/ramp.py --host $(HOST) \
		--headless --csv loadtest/results/ramp --html loadtest/results/ramp.html

.PHONY: destroy
destroy: ## Delete the local k3d cluster
	k3d cluster delete $(CLUSTER)
