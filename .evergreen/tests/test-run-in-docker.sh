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
if bash ./run-mongodb.sh start --docker --local-atlas; then
  echo "ERROR: --local-atlas should be rejected with --docker"
  exit 1
fi
if bash ./run-mongodb.sh start --docker --existing-binaries-dir /tmp/server; then
  echo "ERROR: --existing-binaries-dir should be rejected with --docker"
  exit 1
fi

# USE_DOCKER selects the default image.
USE_DOCKER=1 bash ./run-mongodb.sh start
connect_mongodb
test -f "${MONGO_ORCHESTRATION_HOME}/server.log" || { echo "ERROR: missing ${MONGO_ORCHESTRATION_HOME}/server.log"; ls -la "${MONGO_ORCHESTRATION_HOME}" || true; exit 1; }
# The runner state mirrors under a docker name, since native stop reads
# out.log as host state.
test -f "${MONGO_ORCHESTRATION_HOME}/docker-out.log" || { echo "ERROR: missing ${MONGO_ORCHESTRATION_HOME}/docker-out.log"; exit 1; }
test ! -f "${MONGO_ORCHESTRATION_HOME}/out.log" || { echo "ERROR: docker run leaked out.log into native stop state"; exit 1; }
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

# A bare --docker defers to USE_DOCKER for the image. The stubbed engine starts
# no container, so the assertions read the launcher's output and the stubbed
# engine's recorded args.
stub="$DRIVERS_TOOLS/.evergreen/docker/engine-stub"
stub_log=$(mktemp)
export STUB_LOG="$stub_log"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "$STUB_LOG"\nexit 0\n' > "$stub"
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

# TLS certificate options mount their files at their host paths, which the
# container's config references verbatim.
tlsdir=$(mktemp -d)
touch "$tlsdir/server.pem" "$tlsdir/ca.pem"
: > "$stub_log"
TLS_PEM_KEY_FILE="$tlsdir/server.pem" TLS_CA_FILE="$tlsdir/ca.pem" DOCKER_COMMAND="$stub" timeout 120 bash ./run-mongodb.sh start --docker > /dev/null 2>&1 || true
grep -q -- "-v $tlsdir/server.pem:$tlsdir/server.pem" "$stub_log" || { echo "ERROR: the TLS pem was not mounted"; exit 1; }
grep -q -- "-v $tlsdir/ca.pem:$tlsdir/ca.pem" "$stub_log" || { echo "ERROR: the TLS ca was not mounted"; exit 1; }

# Docker rejects relative mount targets, so relative certificate paths
# resolve against the caller's working directory.
touch "$tlsdir/rel.pem"
: > "$stub_log"
(cd "$tlsdir" && TLS_PEM_KEY_FILE=rel.pem DOCKER_COMMAND="$stub" timeout 120 bash "$DRIVERS_TOOLS/.evergreen/run-mongodb.sh" start --docker > /dev/null 2>&1 || true)
grep -q -- "-v $tlsdir/rel.pem:$tlsdir/rel.pem" "$stub_log" || { echo "ERROR: the relative TLS pem was not mounted at an absolute path"; exit 1; }
grep -q -- "-e TLS_PEM_KEY_FILE=$tlsdir/rel.pem" "$stub_log" || { echo "ERROR: the relative TLS pem was forwarded relative"; exit 1; }
rm -rf "$tlsdir"

# --help prints usage without running lifecycle actions.
: > "$stub_log"
out=$(DOCKER_COMMAND="$stub" timeout 60 bash ./run-mongodb.sh stop --docker --help 2>&1) && rc=0 || rc=$?
test "$rc" -eq 0 || { echo "ERROR: stop --docker --help exited $rc"; exit 1; }
echo "$out" | grep -qi usage || { echo "ERROR: stop --docker --help printed no usage"; exit 1; }
test ! -s "$stub_log" || { echo "ERROR: stop --docker --help called the engine"; exit 1; }

# Stop mirrors the runner state one last time, so the driver test phase's
# output reaches the host before the container goes away.
: > "$stub_log"
DOCKER_COMMAND="$stub" timeout 120 bash ./run-mongodb.sh stop --docker > /dev/null 2>&1 || true
salvage=$(grep -n "exec drivers-evergreen-tools cat .*orchestration/server.log" "$stub_log" | head -1 | cut -d: -f1)
removal=$(grep -n "rm -f drivers-evergreen-tools" "$stub_log" | head -1 | cut -d: -f1)
test -n "$salvage" || { echo "ERROR: stop did not salvage the runner state"; exit 1; }
test -n "$removal" || { echo "ERROR: stop did not remove the container"; exit 1; }
test "$salvage" -lt "$removal" || { echo "ERROR: stop salvaged after removing the container"; exit 1; }
# The expansions stay as start() rewrote them: the container's copies hold
# container paths the host cannot use.
if grep -q "cat .*mo-expansion" "$stub_log"; then
  echo "ERROR: stop salvaged the expansion files"
  exit 1
fi

# The env-driven run-server.sh entry point maps TARGET_IMAGE to the image.
out=$(TARGET_IMAGE=rhel8 DOCKER_COMMAND="$stub" timeout 120 bash docker/run-server.sh 2>&1 || true)
if ! echo "$out" | grep -q "Starting server in the rhel8 container"; then
  echo "ERROR: run-server.sh did not map TARGET_IMAGE=rhel8:" >&2
  echo "$out" >&2
  exit 1
fi
rm -f "$stub" "$stub_log"

popd > /dev/null
make -C ${DRIVERS_TOOLS} test
echo "Run-in-docker test... done."
