"""Unit tests for the run-in-docker module's pure logic: the flag and intent
parsing, the port maps, and the env/credential forwarding policies — the
corners that fail silently. The full start/stop/sharded flow runs live in
../tests/test-run-in-docker.sh. Run with:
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
    def test_env_default(self):
        self.assertEqual(run_server.resolve_topology([], {}), "server")
        self.assertEqual(
            run_server.resolve_topology([], {"TOPOLOGY": "replica_set"}),
            "replica_set",
        )

    def test_flag_overrides_env(self):
        env = {"TOPOLOGY": "replica_set"}
        self.assertEqual(
            run_server.resolve_topology(["--topology", "sharded_cluster"], env),
            "sharded_cluster",
        )
        self.assertEqual(
            run_server.resolve_topology(["--topology=replica_set"], {}),
            "replica_set",
        )

    def test_load_balancer_implies_sharded_unless_explicit(self):
        self.assertEqual(
            run_server.resolve_topology(["--load-balancer"], {}), "sharded_cluster"
        )
        env = {"TOPOLOGY": "replica_set", "LOAD_BALANCER": "1"}
        self.assertEqual(run_server.resolve_topology([], env), "replica_set")


class TestResolveOrchestrationFile(unittest.TestCase):
    def test_env_default_and_flag_override(self):
        self.assertEqual(run_server.resolve_orchestration_file([], {}), "")
        env = {"ORCHESTRATION_FILE": "auth-oidc.json"}
        self.assertEqual(
            run_server.resolve_orchestration_file([], env), "auth-oidc.json"
        )
        self.assertEqual(
            run_server.resolve_orchestration_file(
                ["--orchestration-file", "other.json"], env
            ),
            "other.json",
        )
        self.assertEqual(
            run_server.resolve_orchestration_file(["--orchestration-file=a.json"], {}),
            "a.json",
        )


class TestEngineCommand(unittest.TestCase):
    def test_docker_command_override(self):
        # The seam ../tests/test-run-in-docker.sh uses to run the flow against
        # a stub engine instead of a real daemon.
        with mock.patch.dict(
            os.environ, {"DOCKER_COMMAND": "nerdctl --namespace test"}
        ):
            self.assertEqual(
                run_server.engine_command(), ["nerdctl", "--namespace", "test"]
            )


class TestForwardedEnv(unittest.TestCase):
    def test_only_set_vars_forwarded(self):
        # An empty value would override the matching command-line option in
        # the container, so unset variables must not be forwarded at all.
        env = {"AUTH": "auth", "SSL": "yes", "TOPOLOGY": "", "UNRELATED": "x"}
        self.assertEqual(
            run_server.forwarded_env(env), ["-e", "AUTH=auth", "-e", "SSL=yes"]
        )


class TestPortsFor(unittest.TestCase):
    def test_standalone(self):
        self.assertEqual(run_server.ports_for("server", False), ["27017:27017"])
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
        # Load balancer adds its two ports.
        self.assertEqual(
            run_server.ports_for("sharded_cluster", True)[-2:],
            ["27050:27050", "27051:27051"],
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
        self.assertEqual(
            run_server.resolve_image(["--docker"], {}), ("ubuntu22.04", [])
        )

    def test_bare_docker_defers_to_use_docker(self):
        self.assertEqual(
            run_server.resolve_image(["--docker"], {"USE_DOCKER": "rhel8"}),
            ("rhel8", []),
        )

    def test_explicit_image_wins_over_use_docker(self):
        self.assertEqual(
            run_server.resolve_image(
                ["--docker", "rhel8"], {"USE_DOCKER": "ubuntu22.04"}
            ),
            ("rhel8", []),
        )
        self.assertEqual(
            run_server.resolve_image(["--docker=rhel8"], {}), ("rhel8", [])
        )

    def test_use_docker_forms(self):
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "rhel8"}), ("rhel8", [])
        )
        # 1 means the default image; 0 means off, so also the default here.
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "1"}), ("ubuntu22.04", [])
        )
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

    def test_env_and_flag_precedence(self):
        self.assertTrue(run_server.docker_requested([], {"USE_DOCKER": "1"}))
        self.assertTrue(run_server.docker_requested([], {"USE_DOCKER": "rhel8"}))
        self.assertFalse(run_server.docker_requested([], {}))
        self.assertFalse(run_server.docker_requested([], {"USE_DOCKER": "0"}))
        # An explicit --docker flag forces the container flow even when
        # USE_DOCKER=0: the flag wins over the env.
        self.assertTrue(run_server.docker_requested(["--docker"], {"USE_DOCKER": "0"}))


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


class TestMirrorFile(unittest.TestCase):
    def test_missing_file_is_fatal(self):
        # Every mirrored file exists after a successful start, so a missing
        # one means the run broke: mirror_file must exit, not skip (a skipped
        # mirror fails downstream with a confusing missing-uri error).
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
