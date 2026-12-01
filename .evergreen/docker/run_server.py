#!/usr/bin/env python3
"""Run the orchestration server in the drivers-evergreen-tools container and
expose it to the host.

    run_server.py <start|stop> [--docker [image]] [run-mongodb.sh options...]

Reached two ways: imported by drivers_orchestration._run_docker (the
flag-driven launcher form) and exec'd by docker/run-server.sh (the
env-driven form).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

NAME = "drivers-evergreen-tools"
CONTAINER_NAME = "drivers-evergreen-tools"
CONTAINER_DRIVERS_TOOLS = "/root/drivers-tools"
CONTAINER_URI_TXT = f"{CONTAINER_DRIVERS_TOOLS}/uri.txt"

# The environment variables that drivers-orchestration reads in the container.
FORWARDED_VARS = (
    "AUTH",
    "SSL",
    "TOPOLOGY",
    "LOAD_BALANCER",
    "STORAGE_ENGINE",
    "REQUIRE_API_VERSION",
    "DISABLE_TEST_COMMANDS",
    "MONGODB_VERSION",
    "MONGODB_DOWNLOAD_URL",
    "ORCHESTRATION_FILE",
    "OTEL",
    "SKIP_CRYPT_SHARED",
    "AUTH_AWS",
    "INSTALL_LEGACY_SHELL",
    "GLIBC_TUNABLES",
)

# Not exported by handle-paths.sh: derive it from this file's location
# (docker/ sits directly under .evergreen/).
DRIVERS_TOOLS = Path(
    os.environ.get("DRIVERS_TOOLS") or Path(__file__).resolve().parents[2]
)


def die(message: str) -> None:
    sys.exit(f"Error: {message}")


def engine_command() -> list[str]:
    """The container engine command: docker, sudo podman, or an override."""
    override = os.environ.get("DOCKER_COMMAND")
    if override:
        return shlex.split(override)
    if shutil.which("podman"):
        return [
            "sudo",
            "--preserve-env=AWS_ACCESS_KEY_ID,AWS_SECRET_ACCESS_KEY,"
            "AWS_SESSION_TOKEN,AWS_PROFILE",
            "podman",
            "--storage-opt",
            "ignore_chown_errors=true",
        ]
    return ["docker"]


def run(engine: list[str], *args: str, **kwargs) -> subprocess.CompletedProcess:
    # Every caller inspects returncode itself, so never raise on a non-zero one.
    return subprocess.run([*engine, *args], check=False, **kwargs)


def resolve_topology(args: list[str], env: dict) -> str:
    """The requested topology: the env default, overridden by --topology flags."""
    topology = env.get("TOPOLOGY", "")
    load_balancer = bool(env.get("LOAD_BALANCER"))
    for i, arg in enumerate(args):
        if arg == "--topology" and i + 1 < len(args):
            topology = args[i + 1]
        elif arg.startswith("--topology="):
            topology = arg.split("=", 1)[1]
        elif arg == "--load-balancer":
            load_balancer = True
    if load_balancer and not topology:
        topology = "sharded_cluster"
    return topology or "server"


def resolve_orchestration_file(args: list[str], env: dict) -> str:
    """The orchestration config file: the env default, overridden by --orchestration-file flags."""
    file = env.get("ORCHESTRATION_FILE", "")
    for i, arg in enumerate(args):
        if arg == "--orchestration-file" and i + 1 < len(args):
            file = args[i + 1]
        elif arg.startswith("--orchestration-file="):
            file = arg.split("=", 1)[1]
    return file


def forwarded_env(env: dict) -> list[str]:
    """-e VAR=value arguments for every set variable drivers-orchestration reads.

    Only forward set variables: an empty value would override the matching
    command-line option in drivers-orchestration.
    """
    result = []
    for name in FORWARDED_VARS:
        value = env.get(name)
        if value:
            result += ["-e", f"{name}={value}"]
    return result


def ports_for(topology: str, load_balancer: bool) -> list[str]:
    """The -p port mappings for a topology. Load balancer adds 27050-27051."""
    ports = {
        "server": ["27017:27017"],
        "standalone": ["27017:27017"],
        "replica_set": ["27017:27017", "27018:27018", "27019:27019"],
        "sharded_cluster": [
            "27017:27017",
            "27018:27018",
            "27217:27217",
            "27218:27218",
            "27219:27219",
        ],
    }
    if topology not in ports:
        raise ValueError(f"Error: topology '{topology}' is not supported for --docker.")
    result = list(ports[topology])
    if load_balancer:
        result += ["27050:27050", "27051:27051"]
    return result


def rewrite_container_paths(
    files: list[Path], container_root: str, host_root: str
) -> None:
    """Map the container's DRIVERS_TOOLS in the mirrored expansions back to the
    host's. CRYPT_SHARED_LIB_PATH is blanked: the library exists only in the
    container.
    """
    for file in files:
        if not file.exists():
            continue
        text = file.read_text()
        text = text.replace(container_root, host_root)
        text = re.sub(
            r"^CRYPT_SHARED_LIB_PATH=.*$",
            "CRYPT_SHARED_LIB_PATH=",
            text,
            flags=re.MULTILINE,
        )
        text = re.sub(
            r"^CRYPT_SHARED_LIB_PATH: .*$",
            'CRYPT_SHARED_LIB_PATH: ""',
            text,
            flags=re.MULTILINE,
        )
        file.write_text(text)


def container_running(engine: list[str]) -> bool:
    result = run(
        engine,
        "inspect",
        "-f",
        "{{.State.Running}}",
        CONTAINER_NAME,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() == "true"


def dump_logs(engine: list[str]) -> None:
    run(engine, "logs", CONTAINER_NAME, stdout=sys.stderr, stderr=sys.stderr)


def dump_diagnostics(engine: list[str]) -> None:
    """On a wait timeout, dump the container log, the runner config, and the
    server processes."""
    print("--- container log (tail) ---", file=sys.stderr)
    dump_logs(engine)
    print("--- orchestration config ---", file=sys.stderr)
    result = run(
        engine,
        "exec",
        CONTAINER_NAME,
        "cat",
        f"{CONTAINER_DRIVERS_TOOLS}/.evergreen/orchestration/config.json",
        capture_output=True,
        text=True,
    )
    print(result.stdout or "(no config file)", file=sys.stderr)
    print("--- server processes ---", file=sys.stderr)
    result = run(
        engine,
        "exec",
        CONTAINER_NAME,
        "ps",
        "-ax",
        "-o",
        "pid,args",
        capture_output=True,
        text=True,
    )
    print(result.stdout or "(ps unavailable in this image)", file=sys.stderr)


def wait_for_server(engine: list[str]) -> None:
    # uri.txt appears after orchestration completes: the port is open and the
    # logs and expansions are ready.
    for _ in range(600):
        if (
            run(
                engine, "exec", CONTAINER_NAME, "test", "-s", CONTAINER_URI_TXT
            ).returncode
            == 0
        ):
            return
        if not container_running(engine):
            print(
                "Error: the server container exited before it became ready.",
                file=sys.stderr,
            )
            dump_logs(engine)
            sys.exit(1)
        time.sleep(2)
    print("Error: timed out waiting for orchestration to finish.", file=sys.stderr)
    dump_diagnostics(engine)
    sys.exit(1)


def mirror_file(engine: list[str], source: str, target: Path) -> None:
    """Copy a file out of the container as the invoking user (docker/podman
    cp makes root-owned copies); a failed mirror exits.
    """
    result = run(engine, "exec", CONTAINER_NAME, "cat", source, capture_output=True)
    if result.returncode != 0:
        die(
            f"could not mirror {source} out of the container: "
            f"{result.stderr.decode(errors='replace').strip()}"
        )
    # A root-owned copy from an earlier run would block the write.
    target.unlink(missing_ok=True)
    try:
        target.write_bytes(result.stdout)
    except OSError as e:
        die(f"could not write {target}: {e}")


def mirror_files(engine: list[str]) -> None:
    mo_home = Path(
        os.environ.get("MONGO_ORCHESTRATION_HOME")
        or DRIVERS_TOOLS / ".evergreen/orchestration"
    )
    mo_home.mkdir(parents=True, exist_ok=True)
    mirror_file(
        engine,
        f"{CONTAINER_DRIVERS_TOOLS}/.evergreen/orchestration/server.log",
        mo_home / "server.log",
    )
    mirror_file(
        engine,
        f"{CONTAINER_DRIVERS_TOOLS}/.evergreen/orchestration/out.log",
        mo_home / "out.log",
    )
    mirror_file(engine, CONTAINER_URI_TXT, DRIVERS_TOOLS / "uri.txt")
    mirror_file(
        engine,
        f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.sh",
        DRIVERS_TOOLS / "mo-expansion.sh",
    )
    mirror_file(
        engine,
        f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.yml",
        DRIVERS_TOOLS / "mo-expansion.yml",
    )


def verify_connection() -> None:
    uri = "mongodb://127.0.0.1:27017/?serverSelectionTimeoutMS=10000"
    uri_file = DRIVERS_TOOLS / "uri.txt"
    if uri_file.is_file() and uri_file.read_text().strip():
        uri = uri_file.read_text().strip()
    extra = ""
    ssl = os.environ.get("SSL", "")
    if ssl and ssl != "nossl":
        extra = (
            f"--tls --tlsCAFile {DRIVERS_TOOLS}/.evergreen/x509gen/ca.pem"
            " --tlsAllowInvalidHostnames"
        )
    env = dict(os.environ, MONGODB_URI=uri, MONGOSH_EXTRA_ARGS=extra)
    result = subprocess.run(
        ["bash", str(DRIVERS_TOOLS / ".evergreen/check-connection.sh")],
        env=env,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(result.returncode)


def build_image(engine: list[str], image: str, dockerfile: Path) -> None:
    # On CI, best-effort authenticate the daemon with the Dev Prod ECR
    # registry: anonymous Docker Hub pulls from shared host IPs hit the rate
    # limit. A failed login continues anonymously.
    if os.environ.get("CI"):
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "setup.sh")], check=False
        )
        if result.returncode != 0:
            print(
                "Warning: the ECR login failed; continuing anonymously "
                "(base-image pulls may hit the Docker Hub rate limit).",
                file=sys.stderr,
            )
    context = DRIVERS_TOOLS
    # Docker matches a single-component pattern (like the gitignore "*venv")
    # against root paths only, so nested virtualenvs leak into the context.
    dockerignore = context / ".dockerignore"
    dockerignore.write_text((context / ".gitignore").read_text() + "**/*venv\n")

    platform_parts: list[str] = []
    docker_platform = os.environ.get("DOCKER_PLATFORM", "")
    arch = os.environ.get("ARCH", "")
    if docker_platform:
        platform_parts = shlex.split(docker_platform)
    elif arch:
        platform_parts = ["--platform", f"linux/{arch}"]

    get_id = getattr(os, "getuid", lambda: 1000)
    get_gid = getattr(os, "getgid", lambda: 1000)
    build_args = [
        *platform_parts,
        "-t",
        f"{NAME}:{image}",
        "-f",
        str(dockerfile),
        "--build-arg",
        f"USER_ID={get_id()}",
        "--build-arg",
        f"GROUP_ID={get_gid()}",
        # Build from the repository root so the Dockerfile can copy the tree.
        str(context),
    ]
    # Retry once for transient package-manager failures.
    if run(engine, "build", *build_args).returncode != 0:
        if run(engine, "build", *build_args).returncode != 0:
            die("the image build failed")


def aws_forward_args(env: dict) -> list[str]:
    """-e NAME arguments forwarding the host's AWS identity by name, so secret
    values stay out of the task log. The nightly download presigns with them;
    without them mongodl falls back to the newest stable release.
    """
    version = env.get("MONGODB_VERSION", "")
    private = version in ("latest", "latest-build") or (
        env.get("MONGODL_PRIVATE_ARTIFACTS") == "1"
    )
    if not private:
        return []
    args = []
    for var in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
    ):
        if env.get(var):
            args += ["-e", var]
    if env.get("AWS_PROFILE"):
        args += ["-v", f"{Path.home()}/.aws:/root/.aws:ro"]
    return args


def _scan_docker_flags(args: list[str]) -> tuple[bool, str | None, list[str]]:
    """One scan for docker intent: the --docker flag's presence anywhere in
    the options, its explicit image, and the options with the docker flags
    stripped. resolve_image and docker_requested both parse from here.
    """
    image = None
    requested = False
    forwarded = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            if not arg.startswith("-"):
                image = arg
            else:
                forwarded.append(arg)
            continue
        if arg == "--docker":
            requested = True
            skip_next = True
        elif arg.startswith("--docker="):
            requested = True
            image = arg.split("=", 1)[1]
        else:
            forwarded.append(arg)
    return requested, image, forwarded


def docker_requested(args: list[str], env: dict) -> bool:
    """Whether the caller asked for the container flow: a --docker flag
    anywhere in the options, or USE_DOCKER set to anything but ""/0."""
    requested, _image, _forwarded = _scan_docker_flags(args)
    if requested:
        return True
    return env.get("USE_DOCKER", "") not in ("", "0")


def resolve_image(args: list[str], env: dict) -> tuple[str, list[str]]:
    """The image and the forwarded arguments after docker flag parsing.

    --docker [image] / --docker=<image> may appear anywhere: an explicit
    image wins over USE_DOCKER, a bare --docker defers to it, and
    USE_DOCKER=1 means the default image (ubuntu22.04).
    """
    _requested, image, forwarded = _scan_docker_flags(args)
    if image is None:
        use_docker = env.get("USE_DOCKER", "")
        if use_docker and use_docker not in ("0", "1"):
            image = use_docker
        else:
            image = "ubuntu22.04"
    return image, forwarded


def start(image: str, forwarded_args: list[str]) -> None:
    engine = engine_command()
    if (
        run(
            engine, "info", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
        != 0
    ):
        die("the Docker or Podman daemon is not available.")

    # Reject unsupported combinations.
    if os.environ.get("LOCAL_ATLAS"):
        die("LOCAL_ATLAS is not supported with --docker.")
    if os.environ.get("TLS_PEM_KEY_FILE") or os.environ.get("TLS_CA_FILE"):
        die("TLS_PEM_KEY_FILE and TLS_CA_FILE are not supported with --docker.")
    # Sharded clusters run through the same flow (DRIVERS-3748).
    topology = resolve_topology(forwarded_args, os.environ)
    load_balancer = (
        bool(os.environ.get("LOAD_BALANCER")) or "--load-balancer" in forwarded_args
    )
    # Validate before the image build: fail fast, not after a multi-minute
    # build.
    try:
        port_mappings = ports_for(topology, load_balancer)
    except ValueError as e:
        die(str(e).removeprefix("Error: "))

    if not image:
        die("empty Docker image name.")
    dockerfile = Path(__file__).resolve().parent / image / "Dockerfile"
    if not dockerfile.is_file():
        die(f"no Dockerfile for image '{image}' at {dockerfile}")

    build_image(engine, image, dockerfile)

    entrypoint = os.environ.get("ENTRYPOINT", "/root/local-entrypoint.sh")
    docker_platform = os.environ.get("DOCKER_PLATFORM", "")
    arch = os.environ.get("ARCH", "")
    if docker_platform:
        platform_parts = shlex.split(docker_platform)
    elif arch:
        platform_parts = ["--platform", f"linux/{arch}"]
    else:
        platform_parts = []

    run_args = [
        "-d",
        "--name",
        CONTAINER_NAME,
        *platform_parts,
        *forwarded_env(os.environ),
        *aws_forward_args(os.environ),
    ]

    for mapping in port_mappings:
        run_args += ["-p", mapping]

    # Generated orchestration configs are gitignored, so the image build skips
    # them. Mount the running config when the host has one.
    orchestration_file = resolve_orchestration_file(forwarded_args, os.environ)
    if orchestration_file:
        mount_topology = "server" if topology == "standalone" else topology
        rel = f".evergreen/orchestration/configs/{mount_topology}s/{orchestration_file}"
        host_config = DRIVERS_TOOLS / rel
        if host_config.is_file():
            run_args += ["-v", f"{host_config}:{CONTAINER_DRIVERS_TOOLS}/{rel}"]

    # Share the trace directory so the host can read the exported spans.
    otel_requested = bool(os.environ.get("OTEL")) or "--otel" in forwarded_args
    if otel_requested:
        (DRIVERS_TOOLS / "otel").mkdir(parents=True, exist_ok=True)
        run_args += [
            "-v",
            f"{DRIVERS_TOOLS}/otel:{CONTAINER_DRIVERS_TOOLS}/otel",
            "-e",
            "OTEL_TRACE_DIR_SHARED=1",
        ]

    run(
        engine,
        "rm",
        "-f",
        CONTAINER_NAME,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"Starting server in the {image} container...")
    if (
        run(
            engine, "run", *run_args, f"{NAME}:{image}", entrypoint, *forwarded_args
        ).returncode
        != 0
    ):
        die("the container failed to start.")

    print("Waiting for orchestration to finish...")
    wait_for_server(engine)
    print("Waiting for orchestration to finish... done.")

    mirror_files(engine)
    rewrite_container_paths(
        [DRIVERS_TOOLS / "mo-expansion.sh", DRIVERS_TOOLS / "mo-expansion.yml"],
        CONTAINER_DRIVERS_TOOLS,
        str(DRIVERS_TOOLS),
    )
    print("Verifying connectivity on 27017...")
    verify_connection()
    print("Verifying connectivity on 27017... done.")


def stop() -> None:
    engine = engine_command()
    if (
        run(
            engine, "info", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
        != 0
    ):
        die("the Docker or Podman daemon is not available.")
    print(f"Stopping the {CONTAINER_NAME} container...")
    if (
        container_running(engine)
        or run(
            engine,
            "inspect",
            CONTAINER_NAME,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    ):
        if run(engine, "rm", "-f", CONTAINER_NAME).returncode != 0:
            die("could not remove the container.")
    print(f"Stopping the {CONTAINER_NAME} container... done.")


USAGE = "usage: run_server.py <start|stop> [--docker [image]] [options...]"


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv if argv is None else argv
    if len(argv) < 2:
        print(USAGE, file=sys.stderr)
        sys.exit(1)
    action, forwarded_args = argv[1], argv[2:]
    if action not in ("start", "stop"):
        print(
            f"Error: invalid command '{action}'. Expected 'start' or 'stop'.",
            file=sys.stderr,
        )
        sys.exit(1)
    image, forwarded_args = resolve_image(forwarded_args, os.environ)
    if action == "start":
        start(image, forwarded_args)
    else:
        stop()


if __name__ == "__main__":
    main(sys.argv)
