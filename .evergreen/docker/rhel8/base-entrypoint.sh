#!/usr/bin/env bash
set -eu

# Remove the virtual env and any node install.
rm -rf $DRIVERS_TOOLS/.evergreen/venv || true
rm -rf $DRIVERS_TOOLS/.evergreen/node-artifacts || true

# Start the server, forwarding any options to run-mongodb.sh.
cd $DRIVERS_TOOLS
bash .evergreen/run-mongodb.sh start "$@"

echo "Server started!"
