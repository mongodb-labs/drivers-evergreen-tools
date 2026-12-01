#!/usr/bin/env bash
#
# Tear down docker-related assets.
#
set -eu

SCRIPT_DIR=$(dirname ${BASH_SOURCE[0]})
. $SCRIPT_DIR/../handle-paths.sh

# Find the appropriate docker command.
if command -v podman &> /dev/null; then
    DOCKER="sudo podman"
else
    DOCKER=docker
fi
if ! command -v $DOCKER &> /dev/null; then
    exit 0
fi

# Remove all containers (-f force-removes running ones: the --docker flow's
# container runs detached and keeps its log tail running).
$DOCKER rm -f "$($DOCKER ps -a -q)" &> /dev/null || true

# Remove all images.
$DOCKER rmi -f "$($DOCKER images -a -q)" &> /dev/null || true

# Remove all generated files in this subfolder.
pushd $SCRIPT_DIR > /dev/null

if command -v sudo &> /dev/null; then
    sudo git clean -dffx
else
    git clean -dffx
fi

popd > /dev/null
