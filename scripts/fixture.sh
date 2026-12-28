#!/usr/bin/env bash
# SYNTHETIC data only. Drives the fixture-mode service's mailbox.
# usage: scripts/fixture.sh steady|disconnect|outage|duplicate|account-change|real-account|silent [--seconds N] [--after N]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/backend"
exec .venv/bin/python -m sessionledger.tools.fixture_publisher "$@" --mailbox "$ROOT/.run/fixture-mailbox"
