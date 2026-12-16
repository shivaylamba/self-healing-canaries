.PHONY: up down images status prepare stage merge approve watch-staging watch-prod reset test test-ai-sre bench slides slides-pdf

up:            ; scripts/up.sh
down:          ; scripts/down.sh
images:        ; scripts/build-local.sh
status:        ; scripts/demo/status.sh
prepare:       ; scripts/demo/prepare.sh
stage:         ; scripts/demo/deploy-pr-to-staging.sh
merge:         ; scripts/demo/merge.sh
approve:       ; scripts/demo/approve.sh
watch-staging: ; scripts/demo/watch.sh staging
watch-prod:    ; scripts/demo/watch.sh prod
reset:         ; scripts/demo/reset.sh

test:
	cd apps && go vet ./... && go test ./...
	kubectl kustomize deploy/overlays/staging >/dev/null
	kubectl kustomize deploy/overlays/prod >/dev/null

# AI SRE: unit tests, and the failure benchmark against a real Dapr sidecar
# (needs `pip install -r ai-sre/requirements.txt pytest` and ai-sre/bench/get-dapr.sh).
test-ai-sre: ; cd ai-sre && python3 -m pytest -q tests
bench:       ; python3 ai-sre/bench/bench.py

slides:     ; cd slides && npm run dev
slides-pdf: ; cd slides && npm run export
