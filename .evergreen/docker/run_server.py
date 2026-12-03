#!/usr/bin/env python3
"""Run the orchestration server in the drivers-evergreen-tools container and
expose it to the host.

    run_server.py <start|stop> [--docker [image]] [run-mongodb.sh options...]

Reached two ways: imported by drivers_orchestration._run_docker (the
flag-driven launcher form) and exec'd by docker/run-server.sh (the
env-driven form).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

NAME = "drivers-evergreen-tools"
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
    "TLS_PEM_KEY_FILE",
    "TLS_CA_FILE",
    "TLS_CERT_KEY_FILE",
    # Maps "latest" to "latest-stable" in the container too.
    "GITHUB_ACTION",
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


def require_daemon(engine: list[str]) -> None:
    """Die unless the container daemon answers."""
    if (
        run(
            engine, "info", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode
        != 0
    ):
        die("the Docker or Podman daemon is not available.")


def platform_args() -> list[str]:
    """--platform arguments from DOCKER_PLATFORM or ARCH (e.g. linux/amd64)."""
    docker_platform = os.environ.get("DOCKER_PLATFORM", "")
    if docker_platform:
        return shlex.split(docker_platform)
    arch = os.environ.get("ARCH", "")
    return ["--platform", f"linux/{arch}"] if arch else []


def _parse_options(args: list[str]) -> argparse.Namespace:
    """One scan for the options run_server consumes itself. resolve_topology,
    docker_requested, and resolve_image all parse from here.

    Two parsers because "forwarded" means different things to each: only the
    --docker flag and its image are consumed from the caller's options (the
    rest go verbatim to the container's entrypoint), while the topology and
    orchestration-file options are read without being removed.
    """
    docker_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    # --docker takes an optional image, and an empty one (from a bare --docker
    # or --docker=) defers to USE_DOCKER. argparse will not consume a
    # -prefixed token as the value, so "--docker --topology=x" requests the
    # default image.
    docker_parser.add_argument(
        "--docker", nargs="?", const="", default=None, metavar="image"
    )
    opts, forwarded = docker_parser.parse_known_args(args)

    value_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    value_parser.add_argument("--topology", default=None)
    value_parser.add_argument(
        "--orchestration-file", default=None, dest="orchestration_file"
    )
    value_opts, _ = value_parser.parse_known_args(forwarded)
    opts.topology = value_opts.topology
    opts.orchestration_file = value_opts.orchestration_file
    opts.forwarded = forwarded
    return opts


def resolve_topology(args: list[str], env: dict, load_balancer: bool = False) -> str:
    """The requested topology, with the environment-first precedence
    get_options applies in the container.
    """
    topology = env.get("TOPOLOGY", "") or _parse_options(args).topology
    if load_balancer and not topology:
        return "sharded_cluster"
    return topology or "server"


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
    """The -p port mappings for a topology, published on the host loopback
    only: every consumer is local and the container's server is
    unauthenticated. Load balancer adds 27050-27051.
    """
    ports = {
        "server": [27017],
        "standalone": [27017],
        "replica_set": [27017, 27018, 27019],
        "sharded_cluster": [27017, 27018, 27217, 27218, 27219],
    }
    if topology not in ports:
        raise ValueError(f"topology '{topology}' is not supported for --docker.")
    host_ports = list(ports[topology])
    if load_balancer:
        host_ports += [27050, 27051]
    # A bare map binds every host interface.
    return [
        scope
        for port in host_ports
        for scope in (f"127.0.0.1:{port}:{port}", f"[::1]:{port}:{port}")
    ]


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
        # Explicit LF: bash sources these files, and Windows text-mode writes
        # would give every value a trailing \r.
        with file.open("w", newline="\n") as fid:
            fid.write(text)


def container_running(engine: list[str]) -> bool:
    result = run(
        engine,
        "inspect",
        "-f",
        "{{.State.Running}}",
        NAME,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() == "true"


def dump_logs(engine: list[str]) -> None:
    run(engine, "logs", NAME, stdout=sys.stderr, stderr=sys.stderr)


def wait_for_server(engine: list[str]) -> None:
    # uri.txt appears after orchestration completes: the port is open and the
    # logs and expansions are ready.
    for _ in range(600):
        if run(engine, "exec", NAME, "test", "-s", CONTAINER_URI_TXT).returncode == 0:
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
    dump_logs(engine)
    sys.exit(1)


def mirror_file(engine: list[str], source: str, target: Path) -> None:
    """Copy a file out of the container as the invoking user (docker/podman
    cp makes root-owned copies); a failed mirror exits.
    """
    result = run(engine, "exec", NAME, "cat", source, capture_output=True)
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


def _log_targets() -> dict[Path, str]:
    """The runner's two logs, keyed by target. The out.log holds container
    pids and dbpaths that native stop would read as host state, so it
    mirrors under a docker name.
    """
    mo_home = Path(
        os.environ.get("MONGO_ORCHESTRATION_HOME")
        or DRIVERS_TOOLS / ".evergreen/orchestration"
    )
    mo_home.mkdir(parents=True, exist_ok=True)
    orchestration = f"{CONTAINER_DRIVERS_TOOLS}/.evergreen/orchestration"
    return {
        mo_home / "server.log": f"{orchestration}/server.log",
        mo_home / "docker-out.log": f"{orchestration}/out.log",
    }


def _mirror_targets() -> dict[Path, str]:
    """The container sources and host targets mirrored out of the container,
    keyed by target, since the caller's cwd can alias DRIVERS_TOOLS.
    """
    cwd = Path.cwd()
    return {
        **_log_targets(),
        DRIVERS_TOOLS / "uri.txt": CONTAINER_URI_TXT,
        DRIVERS_TOOLS / "mo-expansion.sh": f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.sh",
        DRIVERS_TOOLS
        / "mo-expansion.yml": f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.yml",
        # Native orchestration writes the expansions to the caller's cwd too.
        cwd / "mo-expansion.sh": f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.sh",
        cwd / "mo-expansion.yml": f"{CONTAINER_DRIVERS_TOOLS}/mo-expansion.yml",
    }


def mirror_files(engine: list[str]) -> None:
    for target, source in _mirror_targets().items():
        mirror_file(engine, source, target)


def salvage_logs(engine: list[str]) -> None:
    """Best-effort final mirror of the runner logs, so the server output from
    the driver test phase, which the start-time mirror missed, still reaches
    the host. The expansions stay as start() rewrote them: the container's
    copies hold container paths the host cannot use.
    """
    for target, source in _log_targets().items():
        result = run(engine, "exec", NAME, "cat", source, capture_output=True)
        if result.returncode != 0 or not result.stdout:
            # An empty fetch keeps whatever an earlier mirror wrote.
            continue
        target.unlink(missing_ok=True)
        try:
            target.write_bytes(result.stdout)
        except OSError:
            pass


def tls_requested(forwarded_args: list[str], config_file: Path) -> bool:
    """Whether the deployment expects TLS connections, with the explicit
    config deciding first, as get_orchestration_data's file selection does.
    """
    if config_file.is_file():
        return "sslParams" in config_file.read_text()
    ssl = os.environ.get("SSL", "")
    if ssl:
        # get_options compares the variable case-insensitively.
        return ssl.lower() != "nossl"
    return "--ssl" in forwarded_args


def tls_ca_file(forwarded_args: list[str], config_file: Path) -> str:
    """The CA for the connectivity check: the caller's, the selected
    config's own, or x509gen's.
    """
    if not tls_requested(forwarded_args, config_file):
        return ""
    ca = os.environ.get("TLS_CA_FILE", "")
    if not ca and config_file.is_file():
        # The config's token stands for this checkout's path.
        params = json.loads(config_file.read_text()).get("sslParams", {})
        ca = params.get("sslCAFile", "")
        ca = ca.replace("ABSOLUTE_PATH_REPLACEMENT_TOKEN", str(DRIVERS_TOOLS))
    return ca or f"{DRIVERS_TOOLS}/.evergreen/x509gen/ca.pem"


def check_extra_args(forwarded_args: list[str], config_file: Path) -> str:
    """The extra mongosh arguments for the connectivity check: the API
    version when the server requires one.
    """
    extra = ""
    if (
        os.environ.get("REQUIRE_API_VERSION")
        or "--require-api-version" in forwarded_args
    ):
        extra += " --apiVersion 1"
    return extra


def _mongosh_installed(bin_dir: Path) -> bool:
    """Whether the shell is present, under the POSIX or the Windows name."""
    return (bin_dir / "mongosh").is_file() or (bin_dir / "mongosh.exe").is_file()


def bootstrap_mongosh() -> None:
    """Install the shell with mongosh_dl when missing, so the connectivity
    check does not resolve a download for the host distro.
    """
    bin_dir = Path(os.environ.get("MONGODB_BINARIES") or DRIVERS_TOOLS / "mongodb/bin")
    if _mongosh_installed(bin_dir):
        return
    subprocess.run(
        [
            "uv",
            "run",
            "--no-project",
            "python",
            "mongosh_dl.py",
            "--out",
            str(bin_dir),
            # The archive extracts to <root>/bin/mongosh.
            "--strip-path-components",
            "2",
            "--retries",
            "5",
        ],
        cwd=str(DRIVERS_TOOLS / ".evergreen"),
        check=False,
    )
    if not _mongosh_installed(bin_dir):
        die("could not install mongosh for the connectivity check.")


def verify_connection(forwarded_args: list[str], config_file: Path) -> None:
    uri = (
        DRIVERS_TOOLS / "uri.txt"
    ).read_text().strip() or "mongodb://127.0.0.1:27017/?serverSelectionTimeoutMS=10000"
    bootstrap_mongosh()
    env = dict(
        os.environ,
        MONGODB_URI=uri,
        MONGOSH_EXTRA_ARGS=check_extra_args(forwarded_args, config_file),
        MONGOSH_TLS_CA_FILE=tls_ca_file(forwarded_args, config_file),
    )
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

    get_id = getattr(os, "getuid", lambda: 1000)
    get_gid = getattr(os, "getgid", lambda: 1000)
    build_args = [
        *platform_args(),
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


def aws_forward_args(args: list[str], env: dict) -> list[str]:
    """-e NAME arguments forwarding the host's AWS identity by name, so secret
    values stay out of the task log. Only nightly downloads need it, so the
    effective version follows the container's precedence, where
    MONGODB_VERSION overrides --version.
    """
    version = env.get("MONGODB_VERSION", "")
    if not version:
        for i, arg in enumerate(args):
            if (
                arg == "--version"
                and i + 1 < len(args)
                and not args[i + 1].startswith("-")
            ):
                version = args[i + 1]
                break
            if arg.startswith("--version="):
                version = arg.split("=", 1)[1]
                break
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


def _flag_value(flag: str, args: list[str]) -> str:
    """The value of a --flag value / --flag=value option, or ""."""
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(f"{flag}="):
            return arg.split("=", 1)[1]
    return ""


def tls_cert_files(args: list[str], env: dict) -> list[Path]:
    """The TLS certificate files the deployment references, from the
    environment and the flags, with the environment-first precedence
    get_options applies. The container's config references them verbatim, so
    they are mounted at their host paths.
    """
    values = [
        env.get("TLS_PEM_KEY_FILE") or _flag_value("--tls-pem-key-file", args),
        env.get("TLS_CA_FILE") or _flag_value("--tls-ca-file", args),
        env.get("TLS_CERT_KEY_FILE") or _flag_value("--tls-cert-key-file", args),
    ]
    return [Path(value) for value in values if value]


def absolutize_tls_cert_paths(args: list[str]) -> None:
    """Resolve the certificate paths in the environment, so the docker mounts
    and the container's config reference absolute paths. The forwarded
    variables then override the relative flag values inside the container.
    """
    for var in ("TLS_PEM_KEY_FILE", "TLS_CA_FILE", "TLS_CERT_KEY_FILE"):
        flag = f"--{var.lower().replace('_', '-')}"
        value = os.environ.get(var) or _flag_value(flag, args)
        if value:
            os.environ[var] = str(Path(value).resolve())


def docker_requested(args: list[str], env: dict) -> bool:
    """Whether the caller asked for the container flow: a --docker flag
    anywhere in the options, or USE_DOCKER set to anything but ""/0."""
    if _parse_options(args).docker is not None:
        return True
    return env.get("USE_DOCKER", "") not in ("", "0")


def resolve_image(args: list[str], env: dict) -> tuple[str, list[str]]:
    """The image and the forwarded arguments after docker flag parsing.

    --docker [image] / --docker=<image> may appear anywhere: an explicit
    image wins over USE_DOCKER, while a bare --docker, --docker=, USE_DOCKER=1
    (and 0, off) all mean the default image (ubuntu22.04).
    """
    opts = _parse_options(args)
    image = opts.docker or None
    if image is None:
        use_docker = env.get("USE_DOCKER", "")
        if use_docker and use_docker not in ("0", "1"):
            image = use_docker
        else:
            image = "ubuntu22.04"
    return image, opts.forwarded


def start(image: str, forwarded_args: list[str]) -> None:
    # A Windows host path cannot be a mount target for the Linux image.
    if sys.platform in ("win32", "cygwin", "msys"):
        die("--docker does not support Windows hosts.")
    engine = engine_command()
    require_daemon(engine)

    # Reject unsupported combinations, env or flag form.
    if os.environ.get("LOCAL_ATLAS") or "--local-atlas" in forwarded_args:
        die("LOCAL_ATLAS is not supported with --docker.")
    # The host's binaries match the host distro, not the container image.
    if _flag_value("--existing-binaries-dir", forwarded_args):
        die("--existing-binaries-dir is not supported with --docker.")
    # Sharded clusters run through the same flow (DRIVERS-3748).
    load_balancer = (
        bool(os.environ.get("LOAD_BALANCER")) or "--load-balancer" in forwarded_args
    )
    topology = resolve_topology(forwarded_args, os.environ, load_balancer)
    # Validate before the image build: fail fast, not after a multi-minute
    # build.
    try:
        port_mappings = ports_for(topology, load_balancer)
    except ValueError as e:
        die(str(e))

    dockerfile = Path(__file__).resolve().parent / image / "Dockerfile"
    if not dockerfile.is_file():
        die(f"no Dockerfile for image '{image}' at {dockerfile}")

    build_image(engine, image, dockerfile)

    entrypoint = os.environ.get("ENTRYPOINT", "/root/local-entrypoint.sh")

    # The mounts and the forwarded variables need absolute paths, so resolve
    # them before building the run arguments.
    absolutize_tls_cert_paths(forwarded_args)

    run_args = [
        "-d",
        "--name",
        NAME,
        *platform_args(),
        *forwarded_env(os.environ),
        *aws_forward_args(forwarded_args, os.environ),
    ]

    for mapping in port_mappings:
        run_args += ["-p", mapping]

    # Mount the TLS certificate files at their host paths, since the
    # container's config references them verbatim.
    for cert_file in tls_cert_files(forwarded_args, os.environ):
        if not cert_file.is_file():
            die(f"the TLS certificate file {cert_file} does not exist.")
        run_args += ["-v", f"{cert_file}:{cert_file}"]

    # Generated orchestration configs are gitignored, so the image build skips
    # them. Mount the running config when the host has one.
    orchestration_file = (
        os.environ.get("ORCHESTRATION_FILE", "")
        or _parse_options(forwarded_args).orchestration_file
    )
    host_config = Path("")
    if orchestration_file:
        mount_topology = "server" if topology == "standalone" else topology
        rel = f".evergreen/orchestration/configs/{mount_topology}s/{orchestration_file}"
        host_config = DRIVERS_TOOLS / rel
        if host_config.is_file():
            run_args += ["-v", f"{host_config}:{CONTAINER_DRIVERS_TOOLS}/{rel}"]

    run(
        engine,
        "rm",
        "-f",
        NAME,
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
        [
            DRIVERS_TOOLS / "mo-expansion.sh",
            DRIVERS_TOOLS / "mo-expansion.yml",
            Path.cwd() / "mo-expansion.sh",
            Path.cwd() / "mo-expansion.yml",
        ],
        CONTAINER_DRIVERS_TOOLS,
        str(DRIVERS_TOOLS),
    )
    print("Verifying connectivity on 27017...")
    verify_connection(forwarded_args, host_config)
    print("Verifying connectivity on 27017... done.")


def stop() -> None:
    engine = engine_command()
    require_daemon(engine)
    print(f"Stopping the {NAME} container...")
    # inspect succeeds for running and stopped containers alike: rm only when
    # one exists, so stop is idempotent.
    exists = (
        run(
            engine,
            "inspect",
            NAME,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0
    )
    if exists:
        # A final best-effort mirror: the server logs through the driver
        # test phase, which the start-time mirror missed.
        salvage_logs(engine)
        if run(engine, "rm", "-f", NAME).returncode != 0:
            die("could not remove the container.")
    print(f"Stopping the {NAME} container... done.")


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
    # Help must not run lifecycle actions.
    if "-h" in forwarded_args or "--help" in forwarded_args:
        print(USAGE)
        return
    image, forwarded_args = resolve_image(forwarded_args, os.environ)
    if action == "start":
        start(image, forwarded_args)
    else:
        stop()


if __name__ == "__main__":
    main(sys.argv)
