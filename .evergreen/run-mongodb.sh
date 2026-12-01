#!/usr/bin/env bash
set -eu

# Supported environment variables:
#   AUTH                   Set to "auth" to enable authentication. Defaults to "noauth"
#   ARCH                   Set to the target architecture of the server binaries (e.g. "x86_64", "arm64", etc.). Defaults to the architecture of the machine running the script.
#   SSL                    Set to "yes" to enable SSL. Defaults to "nossl"
#   TOPOLOGY               Set to "server", "replica_set", or "sharded_cluster". Defaults to "server" (i.e. standalone).
#   MONGODB_VERSION        Set the MongoDB version to use. Defaults to "latest-stable".
#   MONGODB_DOWNLOAD_URL   Set the MongoDB download URL to use. Downloaded from directly (no version resolution, so credential-carrying URLs for unpublished builds work); forwarded into docker containers.
#   ORCHESTRATION_FILE     Set the <topology>/<orchestration_file>.json configuration.
#   STORAGE_ENGINE         Set to a non-empty string to use the <topology>/<storage_engine>.json configuration (e.g. STORAGE_ENGINE=inmemory).
#   REQUIRE_API_VERSION    Set to a non-empty string to set the requireApiVersion parameter. Currently only supported for standalone servers.
#   DISABLE_TEST_COMMANDS  Set to a non-empty string to use the <topology>/disableTestCommands.json configuration (e.g. DISABLE_TEST_COMMANDS=1).
#   SKIP_CRYPT_SHARED      Set to a non-empty string to skip downloading crypt_shared
#   LOAD_BALANCER          Set to a non-empty string to enable load balancer. Only supported for sharded clusters.
#   AUTH_AWS               Set to a non-empty string to enable MONGODB-AWS authentication.
#   PYTHON                 Set the Python binary to use.
#   LOCAL_ATLAS            Set to use mongodb-atlas-local to start the server.
#   INSTALL_LEGACY_SHELL   Set to a non-empty string to install the legacy mongo shell.
#   TLS_PEM_KEY_FILE       Set a .pem file that contains the TLS certificate and key for the server
#   TLS_CA_FILE            Set a .pem file that contains the root certificate chain for the server
#   OTEL                   Set to a non-empty string to enable the OpenTelemetry file exporter on every mongod/mongos (requires MongoDB 9.0+ and a Linux server; non-Linux hosts are switched to docker mode automatically; stop with the same setting; exports OTEL_TRACE_DIR through mo-expansion). See .evergreen/orchestration/README.md.
#
# Pass --docker [image], or set USE_DOCKER, to run the server in a container
# instead of on this host. The image names a directory under .evergreen/docker
# and defaults to ubuntu22.04. See .evergreen/docker/README.md.

# This script must run under bash: ensure-uv.sh requires it.
SCRIPT_DIR=$(dirname "${BASH_SOURCE[0]}")
. $SCRIPT_DIR/handle-paths.sh

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 {start|stop}" >&2
  exit 1
fi

action="$1"
shift

# drivers-orchestration owns the flag parsing (--docker [image], USE_DOCKER,
# the OTEL auto-switch) and the dispatch; this launcher ensures the runtime
# (uv, the refreshed CLIs) and the paths. --package drivers-orchestration
# syncs that member's dependencies (psutil, mongo-orchestration): the
# workspace root is virtual and its own environment installs none of them.
case "$action" in
  start)
    . $SCRIPT_DIR/ensure-uv.sh
    ensure_uv || exit 1
    # Ensure the CLIs are up to date (the pymongo pins follow MONGODB_VERSION).
    # Direct drivers-orchestration callers run install-cli.sh themselves.
    bash $SCRIPT_DIR/orchestration/setup.sh
    export DRIVERS_TOOLS MONGO_ORCHESTRATION_HOME MONGODB_BINARIES
    exec uv run --quiet --project "$DRIVERS_TOOLS" --package drivers-orchestration python "$SCRIPT_DIR/orchestration/drivers_orchestration.py" run --mongodb-runner "$@"
    ;;
  stop)
    . $SCRIPT_DIR/ensure-uv.sh
    ensure_uv || exit 1
    bash $SCRIPT_DIR/orchestration/setup.sh
    export DRIVERS_TOOLS MONGO_ORCHESTRATION_HOME MONGODB_BINARIES
    exec uv run --quiet --project "$DRIVERS_TOOLS" --package drivers-orchestration python "$SCRIPT_DIR/orchestration/drivers_orchestration.py" stop "$@"
    ;;
  *)
    echo "Error: invalid command '$action'. Expected 'start' or 'stop'." >&2
    echo "Usage: $0 {start|stop}" >&2
    exit 1
    ;;
esac
