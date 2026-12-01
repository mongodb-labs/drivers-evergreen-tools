#!/usr/bin/env bash

# Test the container-run path of run-mongodb.sh (--docker and USE_DOCKER).
set -eu

SCRIPT_DIR=$(dirname ${BASH_SOURCE[0]})
. $SCRIPT_DIR/../handle-paths.sh
. $SCRIPT_DIR/../ensure-uv.sh

pushd $SCRIPT_DIR/.. > /dev/null

ensure_uv || exit 1

# Unit tests for the container-run helpers.
pushd docker > /dev/null
uv run --project "$DRIVERS_TOOLS" python -m unittest test_run_server -v
popd > /dev/null

# MONGODB_DOWNLOAD_URL is downloaded directly, without version resolution.
expected_url="https://downloads.example.com/linux/mongodb-latest.tgz?X-Amz-Signature=SECRET"
url=$(uv run --project "$(pwd)" python mongodl.py --download-url "$expected_url" --no-download | tr -d '\r')
test "${url}" = "${expected_url}"

function connect_mongodb() {
  local uri="${1:-mongodb://127.0.0.1:27017/?directConnection=true&serverSelectionTimeoutMS=10000}"
  $MONGODB_BINARIES/mongosh "$uri" --eval 'db.runCommand({"ping":1})'
}

# Unsupported combinations fail before the image build.
if LOCAL_ATLAS=1 bash ./run-mongodb.sh start --docker; then
  echo "ERROR: LOCAL_ATLAS should be rejected with --docker"
  exit 1
fi
if TLS_PEM_KEY_FILE=/tmp/x.pem bash ./run-mongodb.sh start --docker; then
  echo "ERROR: TLS_PEM_KEY_FILE should be rejected with --docker"
  exit 1
fi

# USE_DOCKER selects the default image.
USE_DOCKER=1 bash ./run-mongodb.sh start
connect_mongodb
test -f "${MONGO_ORCHESTRATION_HOME}/server.log" || { echo "ERROR: missing ${MONGO_ORCHESTRATION_HOME}/server.log"; ls -la "${MONGO_ORCHESTRATION_HOME}" || true; exit 1; }
test -f "${MONGO_ORCHESTRATION_HOME}/out.log" || { echo "ERROR: missing ${MONGO_ORCHESTRATION_HOME}/out.log"; exit 1; }
test -s "${DRIVERS_TOOLS}/uri.txt" || { echo "ERROR: missing ${DRIVERS_TOOLS}/uri.txt"; exit 1; }
bash ./run-mongodb.sh stop --docker
if command -v podman &> /dev/null; then
  DOCKER="sudo podman"
else
  DOCKER=docker
fi
if $DOCKER ps -a --format '{{.Names}}' | grep -qx drivers-evergreen-tools; then
  echo "ERROR: stop --docker left the container behind"
  exit 1
fi

# A replica set maps every member port.
TOPOLOGY=replica_set bash ./run-mongodb.sh start --docker
connect_mongodb
connect_mongodb "mongodb://localhost:27018/?directConnection=true&serverSelectionTimeoutMS=10000"
bash ./run-mongodb.sh stop --docker

# The sharded topology maps the mongos ports (27017, 27018) plus the shard and
# config ports (27217-27219). The listShards assertion pins addShard (DRIVERS-3748).
TOPOLOGY=sharded_cluster bash ./run-mongodb.sh start --docker
connect_mongodb
connect_mongodb "mongodb://localhost:27018/?directConnection=true&serverSelectionTimeoutMS=10000"
shards=$($MONGODB_BINARIES/mongosh "mongodb://localhost:27017/" --quiet --eval 'db.adminCommand({listShards: 1}).shards.length' | tr -d '\r')
test "$shards" -ge 1 || { echo "ERROR: listShards returned no shards (addShard never ran): $shards"; exit 1; }
bash ./run-mongodb.sh stop --docker

# OTel shares its trace directory with the host and rewrites OTEL_TRACE_DIR.
OTEL=1 MONGODB_VERSION=latest bash ./run-mongodb.sh start --docker
# shellcheck disable=SC1091
. "${DRIVERS_TOOLS}/mo-expansion.sh"
case "$OTEL_TRACE_DIR" in
  "$DRIVERS_TOOLS"/*) ;;
  *)
    echo "ERROR: OTEL_TRACE_DIR is not a host path: $OTEL_TRACE_DIR"
    exit 1
    ;;
esac
test -d "${OTEL_TRACE_DIR}/27017"
bash ./run-mongodb.sh stop --docker

# A bare --docker defers to USE_DOCKER for the image. The stubbed engine starts
# no container, so the assertions read only the launcher's output.
stub="$DRIVERS_TOOLS/.evergreen/docker/engine-stub"
printf '#!/usr/bin/env bash\nexit 0\n' > "$stub"
chmod +x "$stub"
out=$(USE_DOCKER=rhel8 DOCKER_COMMAND="$stub" timeout 120 bash ./run-mongodb.sh start --docker 2>&1 || true)
if ! echo "$out" | grep -q "Starting server in the rhel8 container"; then
  echo "ERROR: the stubbed bare --docker start did not defer to USE_DOCKER=rhel8:" >&2
  echo "$out" >&2
  exit 1
fi
out=$(USE_DOCKER=rhel8 DOCKER_COMMAND="$stub" timeout 120 bash ./run-mongodb.sh start --docker ubuntu22.04 2>&1 || true)
if ! echo "$out" | grep -q "Starting server in the ubuntu22.04 container"; then
  echo "ERROR: the stubbed explicit-image start did not pick ubuntu22.04:" >&2
  echo "$out" >&2
  exit 1
fi

# The env-driven run-server.sh entry point maps TARGET_IMAGE to the image.
out=$(TARGET_IMAGE=rhel8 DOCKER_COMMAND="$stub" timeout 120 bash docker/run-server.sh 2>&1 || true)
if ! echo "$out" | grep -q "Starting server in the rhel8 container"; then
  echo "ERROR: run-server.sh did not map TARGET_IMAGE=rhel8:" >&2
  echo "$out" >&2
  exit 1
fi
rm -f "$stub"

popd > /dev/null
make -C ${DRIVERS_TOOLS} test
echo "Run-in-docker test... done."
