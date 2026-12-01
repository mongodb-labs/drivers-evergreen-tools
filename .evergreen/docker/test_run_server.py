"""Unit tests for the run-in-docker module. Run with:
python -m unittest test_run_server -v
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_server


class TestResolveTopology(unittest.TestCase):
    def test_defaults_to_server(self):
        self.assertEqual(run_server.resolve_topology([], {}), "server")

    def test_env_used_when_no_flag(self):
        self.assertEqual(
            run_server.resolve_topology([], {"TOPOLOGY": "replica_set"}),
            "replica_set",
        )

    def test_flag_overrides_env(self):
        args = ["--topology", "sharded_cluster"]
        env = {"TOPOLOGY": "replica_set"}
        self.assertEqual(run_server.resolve_topology(args, env), "sharded_cluster")

    def test_flag_equals_form(self):
        self.assertEqual(
            run_server.resolve_topology(["--topology=replica_set"], {}),
            "replica_set",
        )

    def test_load_balancer_implies_sharded_cluster(self):
        self.assertEqual(
            run_server.resolve_topology(["--load-balancer"], {}), "sharded_cluster"
        )

    def test_load_balancer_does_not_override_explicit_topology(self):
        env = {"TOPOLOGY": "replica_set", "LOAD_BALANCER": "1"}
        self.assertEqual(run_server.resolve_topology([], env), "replica_set")


class TestResolveOrchestrationFile(unittest.TestCase):
    def test_empty_by_default(self):
        self.assertEqual(run_server.resolve_orchestration_file([], {}), "")

    def test_env_used_when_no_flag(self):
        env = {"ORCHESTRATION_FILE": "auth-oidc.json"}
        self.assertEqual(
            run_server.resolve_orchestration_file([], env), "auth-oidc.json"
        )

    def test_flag_overrides_env(self):
        args = ["--orchestration-file", "other.json"]
        env = {"ORCHESTRATION_FILE": "auth-oidc.json"}
        self.assertEqual(run_server.resolve_orchestration_file(args, env), "other.json")

    def test_flag_equals_form(self):
        self.assertEqual(
            run_server.resolve_orchestration_file(["--orchestration-file=a.json"], {}),
            "a.json",
        )


class TestEngineCommand(unittest.TestCase):
    def test_docker_by_default(self):
        with mock.patch.object(run_server.shutil, "which", return_value=None):
            self.assertEqual(run_server.engine_command(), ["docker"])

    def test_podman_preferred_with_sudo_storage_opt(self):
        # The same engine selection the docker scripts use.
        with mock.patch.object(
            run_server.shutil, "which", return_value="/usr/bin/podman"
        ):
            self.assertEqual(
                run_server.engine_command(),
                [
                    "sudo",
                    "--preserve-env=AWS_ACCESS_KEY_ID,AWS_SECRET_ACCESS_KEY,"
                    "AWS_SESSION_TOKEN,AWS_PROFILE",
                    "podman",
                    "--storage-opt",
                    "ignore_chown_errors=true",
                ],
            )

    def test_docker_command_override(self):
        with mock.patch.dict(
            os.environ, {"DOCKER_COMMAND": "nerdctl --namespace test"}
        ):
            self.assertEqual(
                run_server.engine_command(), ["nerdctl", "--namespace", "test"]
            )


class TestForwardedEnv(unittest.TestCase):
    def test_only_set_vars_forwarded(self):
        env = {
            "AUTH": "auth",
            "SSL": "yes",
            "TOPOLOGY": "",
            "UNRELATED": "x",
        }
        self.assertEqual(
            run_server.forwarded_env(env), ["-e", "AUTH=auth", "-e", "SSL=yes"]
        )

    def test_every_forwarded_var_considered(self):
        env = {name: "v" for name in run_server.FORWARDED_VARS}
        result = run_server.forwarded_env(env)
        self.assertEqual(len(result), 2 * len(run_server.FORWARDED_VARS))


class TestPortsFor(unittest.TestCase):
    def test_standalone(self):
        self.assertEqual(run_server.ports_for("server", False), ["27017:27017"])

    def test_standalone_alias(self):
        self.assertEqual(run_server.ports_for("standalone", False), ["27017:27017"])

    def test_replica_set(self):
        self.assertEqual(
            run_server.ports_for("replica_set", False),
            ["27017:27017", "27018:27018", "27019:27019"],
        )

    def test_sharded_cluster(self):
        self.assertEqual(
            run_server.ports_for("sharded_cluster", False),
            ["27017:27017", "27018:27018", "27217:27217", "27218:27218", "27219:27219"],
        )

    def test_load_balancer_ports(self):
        self.assertEqual(
            run_server.ports_for("sharded_cluster", True),
            [
                "27017:27017",
                "27018:27018",
                "27217:27217",
                "27218:27218",
                "27219:27219",
                "27050:27050",
                "27051:27051",
            ],
        )

    def test_unknown_topology_raises(self):
        with self.assertRaisesRegex(ValueError, "not supported"):
            run_server.ports_for("cluster", False)


class TestResolveImage(unittest.TestCase):
    """--docker [image] / --docker=<image> / USE_DOCKER resolve to the image,
    and the docker flags are stripped from the forwarded arguments.
    """

    def test_default_image(self):
        self.assertEqual(run_server.resolve_image([], {}), ("ubuntu22.04", []))

    def test_bare_docker_defers_to_use_docker(self):
        self.assertEqual(
            run_server.resolve_image(["--docker"], {"USE_DOCKER": "rhel8"}),
            ("rhel8", []),
        )

    def test_bare_docker_without_use_docker(self):
        self.assertEqual(
            run_server.resolve_image(["--docker"], {}), ("ubuntu22.04", [])
        )

    def test_explicit_image_wins_over_use_docker(self):
        self.assertEqual(
            run_server.resolve_image(
                ["--docker", "rhel8"], {"USE_DOCKER": "ubuntu22.04"}
            ),
            ("rhel8", []),
        )

    def test_equals_form(self):
        self.assertEqual(
            run_server.resolve_image(["--docker=rhel8"], {}), ("rhel8", [])
        )

    def test_use_docker_selects_the_image(self):
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "rhel8"}), ("rhel8", [])
        )

    def test_use_docker_one_means_the_default_image(self):
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "1"}), ("ubuntu22.04", [])
        )

    def test_use_docker_zero_means_the_default_image(self):
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "0"}), ("ubuntu22.04", [])
        )

    def test_docker_flags_are_not_forwarded(self):
        self.assertEqual(
            run_server.resolve_image(["--docker", "rhel8", "--otel"], {}),
            ("rhel8", ["--otel"]),
        )

    def test_flag_after_bare_docker_is_forwarded_not_dropped(self):
        # --docker consumes only a non-flag image value; a following flag is an
        # option, not the image, and must survive.
        self.assertEqual(
            run_server.resolve_image(["--docker", "--otel"], {}),
            ("ubuntu22.04", ["--otel"]),
        )

    def test_docker_flag_is_found_after_other_options(self):
        # run-mongodb.sh forwards its own options too (--mongodb-runner); the
        # scan finds --docker anywhere in them.
        self.assertEqual(
            run_server.resolve_image(["--mongodb-runner", "--docker", "rhel8"], {}),
            ("rhel8", ["--mongodb-runner"]),
        )

    def test_empty_image_name_is_preserved_for_start_to_reject(self):
        self.assertEqual(run_server.resolve_image(["--docker="], {}), ("", []))


class TestDockerRequested(unittest.TestCase):
    """docker_requested is the single docker-intent parser (also consumed by
    drivers_orchestration._docker_requested): a --docker flag anywhere in the
    options or a USE_DOCKER other than ""/0 means the container flow.
    """

    def test_flag_anywhere(self):
        self.assertTrue(
            run_server.docker_requested(["--topology", "server", "--docker"], {})
        )
        self.assertTrue(run_server.docker_requested(["--docker=rhel8"], {}))

    def test_use_docker(self):
        self.assertTrue(run_server.docker_requested([], {"USE_DOCKER": "1"}))
        self.assertTrue(run_server.docker_requested([], {"USE_DOCKER": "rhel8"}))

    def test_off(self):
        self.assertFalse(run_server.docker_requested([], {}))
        self.assertFalse(run_server.docker_requested([], {"USE_DOCKER": ""}))
        self.assertFalse(run_server.docker_requested([], {"USE_DOCKER": "0"}))

    def test_bare_flag_over_use_docker_zero(self):
        # An explicit --docker flag forces the container flow even when
        # USE_DOCKER=0 (the flag wins over the env); without the flag the env
        # value alone decides.
        self.assertTrue(run_server.docker_requested(["--docker"], {"USE_DOCKER": "0"}))
        self.assertFalse(run_server.docker_requested([], {"USE_DOCKER": "0"}))


class TestBuildImageLogin(unittest.TestCase):
    """On Evergreen, anonymous Docker Hub pulls from shared host IPs hit the
    rate limit: build_image authenticates the daemon (docker/setup.sh, the Dev
    Prod ECR registry) before the build. Off CI, no login is attempted.
    """

    def _build(self, env):
        calls = []

        def fake_subprocess_run(argv, **kwargs):
            calls.append(("subprocess", tuple(argv)))
            return mock.Mock(returncode=0)

        def fake_run(engine, *args, **kwargs):
            calls.append(("engine", args))
            return mock.Mock(returncode=0)

        with mock.patch.dict(os.environ, env), mock.patch.object(
            run_server.subprocess, "run", side_effect=fake_subprocess_run
        ), mock.patch.object(run_server, "run", side_effect=fake_run):
            run_server.build_image(
                ["docker"],
                "ubuntu22.04",
                Path(__file__).resolve().parent / "ubuntu22.04" / "Dockerfile",
            )
        return calls

    def test_ci_authenticates_before_the_build(self):
        calls = self._build({"CI": "true"})
        # The login (setup.sh) must precede the image build: the base-image
        # pull happens during it.
        self.assertTrue(
            any(kind == "subprocess" and "setup.sh" in argv[1] for kind, argv in calls)
        )
        self.assertTrue(
            any(kind == "engine" and args[:1] == ("build",) for kind, args in calls)
        )

    def test_no_ci_skips_the_login(self):
        calls = self._build({"CI": ""})
        self.assertNotIn("subprocess", [kind for kind, _ in calls])


class TestShardedAllowed(unittest.TestCase):
    """A sharded start completes and maps the sharded ports (the live flow runs
    in the sharded block of tests/test-run-in-docker.sh).
    """

    def _start_sharded(self, env):
        """Run start() to completion with a stubbed engine; return every engine
        invocation's args."""
        invocations = []

        def fake_run(engine, *args, **kwargs):
            invocations.append(("engine", args))
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")

        def fake_subprocess_run(argv, *rest, **kwargs):
            invocations.append(("subprocess", (argv, *tuple(rest))))
            return mock.Mock(returncode=0, stdout=b"", stderr=b"")

        with mock.patch.dict(os.environ, env), mock.patch.object(
            run_server, "run", side_effect=fake_run
        ), mock.patch.object(
            run_server.subprocess, "run", side_effect=fake_subprocess_run
        ), mock.patch.object(run_server, "wait_for_server"), mock.patch.object(
            run_server, "mirror_files"
        ), mock.patch.object(run_server, "rewrite_container_paths"), mock.patch.object(
            run_server, "verify_connection"
        ):
            run_server.start("ubuntu22.04", [])
        return invocations

    def _docker_run_args(self, invocations):
        engine_invocations = [args for kind, args in invocations if kind == "engine"]
        return next(args for args in engine_invocations if args[0] == "run")

    def test_sharded_cluster_completes_with_the_sharded_port_map(self):
        invocations = self._start_sharded({"TOPOLOGY": "sharded_cluster"})
        run_args = self._docker_run_args(invocations)
        for mapping in (
            "27017:27017",
            "27018:27018",
            "27217:27217",
            "27218:27218",
            "27219:27219",
        ):
            self.assertIn(mapping, run_args)

    def test_load_balancer_implies_sharded_and_proceeds(self):
        invocations = self._start_sharded({"LOAD_BALANCER": "1"})
        run_args = self._docker_run_args(invocations)
        self.assertIn("27050:27050", run_args)
        self.assertIn("27051:27051", run_args)


class TestRewriteContainerPaths(unittest.TestCase):
    CONTAINER = "/root/drivers-tools"
    HOST = "/host/drivers-tools"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "mo-expansion.sh").write_text(
            f'MONGODB_URI="mongodb://x"\n'
            f'CRYPT_SHARED_LIB_PATH="{self.CONTAINER}/mongo_crypt_v1.so"\n'
            f"OTEL_TRACE_DIR={self.CONTAINER}/otel/27017\n"
        )
        (self.dir / "mo-expansion.yml").write_text(
            f"MONGODB_URI: mongodb://x\n"
            f'CRYPT_SHARED_LIB_PATH: "{self.CONTAINER}/mongo_crypt_v1.so"\n'
            f"OTEL_TRACE_DIR: {self.CONTAINER}/otel/27017\n"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_rewrite_and_blank(self):
        run_server.rewrite_container_paths(
            [self.dir / "mo-expansion.sh", self.dir / "mo-expansion.yml"],
            self.CONTAINER,
            self.HOST,
        )
        sh = (self.dir / "mo-expansion.sh").read_text()
        yml = (self.dir / "mo-expansion.yml").read_text()
        # Container paths are rewritten to host paths everywhere.
        self.assertNotIn(self.CONTAINER, sh)
        self.assertNotIn(self.CONTAINER, yml)
        self.assertIn(f"{self.HOST}/otel/27017", sh)
        self.assertIn(f"{self.HOST}/otel/27017", yml)
        # The crypt-shared library exists only in the container: blank, not dangling.
        self.assertIn("CRYPT_SHARED_LIB_PATH=", sh)
        self.assertIn('CRYPT_SHARED_LIB_PATH: ""', yml)
        self.assertNotIn("mongo_crypt_v1.so", sh)
        self.assertNotIn("mongo_crypt_v1.so", yml)

    def test_missing_files_ignored(self):
        # Must not raise for files the run did not produce.
        run_server.rewrite_container_paths(
            [self.dir / "nope.sh"], self.CONTAINER, self.HOST
        )


class TestContainerName(unittest.TestCase):
    def test_container_name_constant(self):
        # External contract: the name appears in README's `podman logs
        # drivers-evergreen-tools` example and in the test scripts.
        self.assertEqual(run_server.CONTAINER_NAME, "drivers-evergreen-tools")


class TestAwsForwarding(unittest.TestCase):
    def setUp(self):
        for var in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_PROFILE",
            "MONGODL_PRIVATE_ARTIFACTS",
            "MONGODB_VERSION",
        ):
            os.environ.pop(var, None)

    tearDown = setUp

    def test_latest_forwards_aws_identity_by_name(self):
        # Forward the host's identity BY NAME: the values stay out of the
        # start command and the task log.
        env = {
            "MONGODB_VERSION": "latest",
            "AWS_ACCESS_KEY_ID": "key",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "AWS_SESSION_TOKEN": "token",
        }
        self.assertEqual(
            run_server.aws_forward_args(env),
            [
                "-e",
                "AWS_ACCESS_KEY_ID",
                "-e",
                "AWS_SECRET_ACCESS_KEY",
                "-e",
                "AWS_SESSION_TOKEN",
            ],
        )

    def test_published_versions_forward_nothing(self):
        self.assertEqual(run_server.aws_forward_args({"MONGODB_VERSION": "4.2"}), [])

    def test_private_artifacts_opt_in(self):
        env = {"MONGODL_PRIVATE_ARTIFACTS": "1", "AWS_ACCESS_KEY_ID": "key"}
        self.assertEqual(run_server.aws_forward_args(env), ["-e", "AWS_ACCESS_KEY_ID"])

    def test_latest_build_also_forwards(self):
        env = {"MONGODB_VERSION": "latest-build", "AWS_SESSION_TOKEN": "token"}
        self.assertEqual(run_server.aws_forward_args(env), ["-e", "AWS_SESSION_TOKEN"])


class TestMirrorFile(unittest.TestCase):
    def test_writes_as_the_invoking_user(self):
        """docker/podman cp makes root-owned copies. The mirror must write
        user-owned files so rewrite_container_paths can edit them."""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "server.log"

            def fake_run(engine, *args, **kwargs):
                self.assertEqual(args[0], "exec")
                self.assertEqual(args[1], run_server.CONTAINER_NAME)
                result = mock.Mock()
                result.returncode = 0
                result.stdout = b"the log line\n"
                return result

            with mock.patch.object(run_server, "run", side_effect=fake_run):
                run_server.mirror_file(["docker"], "/root/x/server.log", target)
            self.assertEqual(target.read_bytes(), b"the log line\n")

    def test_missing_file_is_fatal(self):
        # Every mirrored file exists after a successful start, so a missing
        # one means the run broke: mirror_file must exit, not skip.
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "server.log"

            def fake_run(engine, *args, **kwargs):
                result = mock.Mock()
                result.returncode = 1
                result.stdout = b""
                result.stderr = b"no such file"
                return result

            with mock.patch.object(run_server, "run", side_effect=fake_run):
                with self.assertRaises(SystemExit):
                    run_server.mirror_file(["docker"], "/root/x/missing", target)
            self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
