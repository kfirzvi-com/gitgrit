#!/usr/bin/env bash
# Run Trivy the way CI does: the same pinned image, with ./trivy.yaml and
# ./.trivyignore.yaml picked up from the repo root. Any trivy arguments pass
# through, e.g.
#
#   scripts/trivy.sh fs --scanners vuln,secret,misconfig .
#   scripts/trivy.sh image ghcr.io/kfirzvi-com/gitgrit:latest
#
# Pinned by digest, not tag: Trivy's own release tags were hijacked in a
# 2026 supply-chain attack, and a security scanner sees every secret in CI.
# To upgrade: pick a release at least two weeks old, then
#   docker buildx imagetools inspect aquasec/trivy:<version>
set -euo pipefail

TRIVY_IMAGE="aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb"
CACHE_DIR="${TRIVY_CACHE_DIR:-${HOME}/.cache/trivy-docker}"
mkdir -p "${CACHE_DIR}"

# The Docker socket lets `trivy image` scan images that only exist locally
# (e.g. a freshly built sandbox image). TRIVY_USERNAME/TRIVY_PASSWORD, when
# set, authenticate pulls from a private registry such as GHCR.
exec docker run --rm \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "${CACHE_DIR}:/root/.cache/trivy" \
    -v "${PWD}:/src" -w /src \
    -e TRIVY_USERNAME -e TRIVY_PASSWORD \
    "${TRIVY_IMAGE}" "$@"
