# Drivers Evergreen Tools Dockerfile

The `Dockerfile` and scripts can be used to run a local server in a container.

Additionally, you can build a [container](#driver-testing-using-this-container)
for your Driver that shares the binary files and communicates with this container.

You will need podman (or Docker) installed and running locally.

## Log in to Docker

Run the `setup.sh` script to log into docker.  This is needed when using the ECR pull-through
cache that DevProd maintains.  This script can be run after assuming the Drivers test secrets role.  For example:

```yaml
"docker login":
  - command: ec2.assume_role
    params:
    role_arn: ${drivers_test_secrets_role}
  - command: subprocess.exec
    type: test
    params:
    binary: bash
    include_expansions_in_env: [AWS_SECRET_ACCESS_KEY, AWS_ACCESS_KEY_ID, AWS_SESSION_TOKEN]
    args: ["${DRIVERS_TOOLS}/.evergreen/docker/setup.sh"]
```

`login.py` runs with `uv`, with its boto3 dependency coming from the `docker` group in the root
`pyproject.toml` (the root is passed explicitly because the group is defined there):

```bash
uv run --project "$DRIVERS_TOOLS" --group docker python login.py
```

## Run from the host

`run-mongodb.sh start --docker [image]` builds one of these images, starts
the server in it, mirrors `server.log` and `out.log` to the host, and checks
connectivity on 27017. The image defaults to `ubuntu22.04`; set `USE_DOCKER`
to `1` or to an image name instead of passing the flag. On Evergreen the flow
first authenticates the daemon with the Dev Prod ECR registry
(`docker/setup.sh`: anonymous Docker Hub pulls from shared host IPs hit the
rate limit). Stop with `run-mongodb.sh stop --docker`.

Sharded clusters map the mongos ports (27017, 27018) and the shard and config
ports (27217-27219).

`run-server.sh` is the env-driven form of the same flow: it accepts the
`TARGET_IMAGE` env var to pick the image and returns once the server is up.
Stop it with `run-mongodb.sh stop --docker`.

A local server is run the same way, from this directory:

```bash
bash ../run-mongodb.sh start --docker
```

The environment variables used by `drivers-orchestration` are passed through
to the container:

```
AUTH
SSL
TOPOLOGY
LOAD_BALANCER
STORAGE_ENGINE
REQUIRE_API_VERSION
DISABLE_TEST_COMMANDS
MONGODB_VERSION
MONGODB_DOWNLOAD_URL
ORCHESTRATION_FILE
OTEL
SKIP_CRYPT_SHARED
AUTH_AWS
INSTALL_LEGACY_SHELL
GLIBC_TUNABLES
```

The entrypoint can be overridden with `ENTRYPOINT`.
To use a specific architecture, set `DOCKER_PLATFORM` (e.g. `--platform linux/amd64`) or `ARCH`.

`MONGODB_VERSION=latest` or `latest-build` forwards the host's AWS identity
into the container, and the container's mongodl presigns the nightly (archive
and crypt_shared) from the private bucket. Without an AWS identity, mongodl
falls back to the newest stable release; on GitHub Actions runners, `latest`
maps to `latest-stable`. To download an unpublished archive from a URL you
resolve yourself, set `MONGODB_DOWNLOAD_URL`. Unpublished crypt_shared
presigns from the same private bucket; set `SKIP_CRYPT_SHARED=1` to skip it.

Note that the default `TOPOLOGY` is [`servers`](https://github.com/mongodb-labs/drivers-evergreen-tools/tree/master/.evergreen/orchestration/configs/servers) and the default `ORCHESTRATION_FILE` is `basic.json`. For example, to run a replica using the [auth](https://github.com/mongodb-labs/drivers-evergreen-tools/blob/master/.evergreen/orchestration/configs/replica_sets/auth.json) orchestration:

```bash
TOPOLOGY=replica_set ORCHESTRATION_FILE=auth.json bash ../run-mongodb.sh start --docker
```

If you want to test server versions older than 4.4, you can use the rhel8 image, e.g.:

You must also specify `ARCH=amd64` in order to run MongoDB versions older than 4.4 on RHEL8, since `aarch` support
is not available in RHEL8 for those versions.

```bash
ARCH=amd64 TOPOLOGY=replica_set MONGODB_VERSION=4.2 USE_DOCKER=rhel8 bash ../run-mongodb.sh start
```

### Get Logs

The server and orchestration logs are mirrored to
`.evergreen/orchestration/server.log` and `out.log` on the host. The
container's own logs are available with:

```bash
podman logs drivers-evergreen-tools
```

The server logs can be found on the container in /tmp, with the scheme `/tmp/mongo-<port>/mongo.log`.
You can pull them locally using `podman cp`:

```bash
podman cp drivers-evergreen-tools:/tmp/mongo-27017/mongod.log mongod.log
```

## Driver Testing using this container

First, start the server in the container:

```bash
bash ../run-mongodb.sh start --docker
```

You may wish to launch other services at this point, like a load balancer or the
csfle KMIP server.

To launch your driver's Dockerfile, prep the necessary environment variables
and args, and run:

```bash
$DRIVERS_TOOLS/.evergreen/docker/run-client.sh $ARGS
```

You'll have the following env variables available in your container by default.

```
AUTH
SSL
TOPOLOGY
MONGODB_VERSION
MONGODB_BINARIES
CRYPT_SHARED_LIB_PATH
ORCHESTRATION_FILE
SKIP_CRYPT_SHARED_LIB
DRIVERS_TOOLS
```

In the entry point of your container, ensure to run the following to add the
crypt shared and other binaries to your PATH:

```bash
export PATH="$MONGODB_BINARIES:$PATH"
```

## Using Rancher

When using [Rancher Desktop](https://rancherdesktop.io/) on Apple Silicon or other ARM-based systems, it's _might_ be necessary to specify the amd64 architecture since some dependencies and tools are more reliable or only available for amd64.

```
ARCH=amd64 MONGODB_VERSION="8.0" TOPOLOGY=replica_set bash ../run-mongodb.sh start --docker
```
