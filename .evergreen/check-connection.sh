#!/usr/bin/env bash

set -eu

SCRIPT_DIR=$(dirname ${BASH_SOURCE[0]})
. $SCRIPT_DIR/handle-paths.sh

if [ ! -f "${MONGODB_BINARIES}/mongosh" ]; then
    bash -c "source ${DRIVERS_TOOLS}/.evergreen/download-mongodb.sh && download_and_extract_mongosh"
fi

MONGODB_URI=${MONGODB_URI:-"mongodb://127.0.0.1:27017/?serverSelectionTimeoutMS=10000"}
MONGOSH_EXTRA_ARGS=${MONGOSH_EXTRA_ARGS:-}
# A certificate path can hold spaces, so the CA gets its own quoted variable.
TLS_ARGS=()
if [ -n "${MONGOSH_TLS_CA_FILE:-}" ]; then
    TLS_ARGS=(--tls --tlsCAFile "${MONGOSH_TLS_CA_FILE}" --tlsAllowInvalidHostnames)
fi
# Unquoted on purpose: callers pass several arguments in one variable.
# shellcheck disable=SC2086
${MONGODB_BINARIES}/mongosh "${MONGODB_URI}" ${MONGOSH_EXTRA_ARGS} ${TLS_ARGS[@]+"${TLS_ARGS[@]}"} --eval "db.runCommand({\"ping\":1})"
