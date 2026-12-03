#!/usr/bin/env bash
#
# Env-driven entry point for running the server in the drivers docker image;
# run-mongodb.sh --docker is the flag-driven form of the same flow. Starts
# the server and returns when it is up. Stop it with run-mongodb.sh stop --docker.

set -eu

SCRIPT_DIR=$(dirname ${BASH_SOURCE[0]})
. $SCRIPT_DIR/../handle-paths.sh

. $SCRIPT_DIR/../ensure-uv.sh
ensure_uv || exit 1
export DRIVERS_TOOLS MONGO_ORCHESTRATION_HOME MONGODB_BINARIES

IMAGE_ARG=("${TARGET_IMAGE:-ubuntu22.04}")

exec uv run --quiet --project "$DRIVERS_TOOLS" python "$SCRIPT_DIR/run_server.py" start --docker "${IMAGE_ARG[@]+"${IMAGE_ARG[@]}"}" "$@"
