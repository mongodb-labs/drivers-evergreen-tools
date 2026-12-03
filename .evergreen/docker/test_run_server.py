"""Unit tests for the run-in-docker module's pure logic: the flag and intent
parsing, the port maps, and the env and credential forwarding policies that
fail silently.
"""

import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import run_server


class TestResolveTopology(unittest.TestCase):
    def test_env_default_and_flag_override(self):
        self.assertEqual(run_server.resolve_topology([], {}), "server")
        self.assertEqual(
            run_server.resolve_topology([], {"TOPOLOGY": "replica_set"}),
            "replica_set",
        )
        # get_options lets the environment override flags, so env-first keeps
        # the host ports matching the deployment.
        self.assertEqual(
            run_server.resolve_topology(
                ["--topology", "sharded_cluster"], {"TOPOLOGY": "replica_set"}
            ),
            "replica_set",
        )
        self.assertEqual(
            run_server.resolve_topology(["--topology=replica_set"], {}),
            "replica_set",
        )

    def test_load_balancer_implies_sharded_unless_explicit(self):
        self.assertEqual(run_server.resolve_topology([], {}, True), "sharded_cluster")
        self.assertEqual(
            run_server.resolve_topology([], {"TOPOLOGY": "replica_set"}, True),
            "replica_set",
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
    def test_ports(self):
        # Every publish is scoped to the host loopback, both stacks: the
        # container's server is unauthenticated and every consumer is local.
        self.assertEqual(
            run_server.ports_for("server", False),
            ["127.0.0.1:27017:27017", "[::1]:27017:27017"],
        )
        self.assertEqual(
            run_server.ports_for("standalone", False),
            ["127.0.0.1:27017:27017", "[::1]:27017:27017"],
        )
        self.assertEqual(
            run_server.ports_for("replica_set", False),
            [
                "127.0.0.1:27017:27017",
                "[::1]:27017:27017",
                "127.0.0.1:27018:27018",
                "[::1]:27018:27018",
                "127.0.0.1:27019:27019",
                "[::1]:27019:27019",
            ],
        )
        self.assertEqual(
            run_server.ports_for("sharded_cluster", False),
            [
                "127.0.0.1:27017:27017",
                "[::1]:27017:27017",
                "127.0.0.1:27018:27018",
                "[::1]:27018:27018",
                "127.0.0.1:27217:27217",
                "[::1]:27217:27217",
                "127.0.0.1:27218:27218",
                "[::1]:27218:27218",
                "127.0.0.1:27219:27219",
                "[::1]:27219:27219",
            ],
        )
        # Load balancer adds its two ports.
        self.assertEqual(
            run_server.ports_for("sharded_cluster", True)[-4:],
            [
                "127.0.0.1:27050:27050",
                "[::1]:27050:27050",
                "127.0.0.1:27051:27051",
                "[::1]:27051:27051",
            ],
        )
        with self.assertRaisesRegex(ValueError, "not supported"):
            run_server.ports_for("cluster", False)


class TestResolveImage(unittest.TestCase):
    """--docker [image] / --docker=<image> / USE_DOCKER resolve to the image,
    and the docker flags are stripped from the forwarded arguments.
    """

    def test_defaulting(self):
        # A bare --docker, --docker=, USE_DOCKER=1, and USE_DOCKER=0 (off) all
        # mean the default image, while USE_DOCKER names one.
        self.assertEqual(run_server.resolve_image([], {}), ("ubuntu22.04", []))
        self.assertEqual(
            run_server.resolve_image(["--docker"], {}), ("ubuntu22.04", [])
        )
        self.assertEqual(
            run_server.resolve_image(["--docker="], {}), ("ubuntu22.04", [])
        )
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "1"}), ("ubuntu22.04", [])
        )
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "0"}), ("ubuntu22.04", [])
        )
        self.assertEqual(
            run_server.resolve_image(["--docker"], {"USE_DOCKER": "rhel8"}),
            ("rhel8", []),
        )
        self.assertEqual(
            run_server.resolve_image([], {"USE_DOCKER": "rhel8"}), ("rhel8", [])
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

    def test_docker_flags_are_not_forwarded(self):
        self.assertEqual(
            run_server.resolve_image(["--docker", "rhel8", "--otel"], {}),
            ("rhel8", ["--otel"]),
        )

    def test_flag_after_bare_docker_is_forwarded_not_dropped(self):
        # --docker consumes only a non-flag image value, so a following flag
        # is an option, not the image, and must survive.
        self.assertEqual(
            run_server.resolve_image(["--docker", "--otel"], {}),
            ("ubuntu22.04", ["--otel"]),
        )

    def test_docker_flag_is_found_after_other_options(self):
        # run-mongodb.sh forwards its own options too, so the scan finds
        # --docker anywhere among them.
        self.assertEqual(
            run_server.resolve_image(["--mongodb-runner", "--docker", "rhel8"], {}),
            ("rhel8", ["--mongodb-runner"]),
        )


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

    def test_crlf_input_is_normalized(self):
        # The expansions are sourced by sh, so a Windows CRLF write would
        # give every value a trailing carriage return.
        sh_file = self.dir / "mo-expansion.sh"
        sh_file.write_bytes(f'MONGODB_URI="{self.CONTAINER}/x"\r\n'.encode())
        run_server.rewrite_container_paths([sh_file], self.CONTAINER, self.HOST)
        self.assertNotIn(b"\r", sh_file.read_bytes())
        self.assertIn(f"{self.HOST}/x".encode(), sh_file.read_bytes())


class TestTlsRequested(unittest.TestCase):
    def setUp(self):
        for var in ("SSL", "TLS_PEM_KEY_FILE", "TLS_CA_FILE"):
            os.environ.pop(var, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.ssl_config = Path(self.tmp.name) / "basic-ssl.json"
        self.ssl_config.write_text('{"sslParams": {}}')
        self.plain_config = Path(self.tmp.name) / "basic.json"
        self.plain_config.write_text("{}")

    tearDown = setUp

    def test_explicit_config_overrides_env_and_flag(self):
        # An explicit config decides before the SSL variable and the --ssl flag.
        with mock.patch.dict(os.environ, {"SSL": "nossl"}):
            self.assertTrue(run_server.tls_requested([], self.ssl_config))
        with mock.patch.dict(os.environ, {"SSL": "yes"}):
            self.assertFalse(run_server.tls_requested(["--ssl"], self.plain_config))

    def test_flag(self):
        self.assertTrue(run_server.tls_requested(["--ssl"], Path("nope")))
        self.assertFalse(run_server.tls_requested([], Path("nope")))

    def test_ssl_env_case_insensitive(self):
        # get_options compares the SSL variable case-insensitively, so a
        # case-variant NOSSL also runs a plain deployment.
        with mock.patch.dict(os.environ, {"SSL": "NOSSL"}):
            self.assertFalse(run_server.tls_requested([], Path("nope")))
        with mock.patch.dict(os.environ, {"SSL": "TRUE"}):
            self.assertTrue(run_server.tls_requested([], Path("nope")))

    def test_tls_cert_options_do_not_enable_tls(self):
        # The certificate options only substitute paths in an already-TLS config.
        env = {"TLS_PEM_KEY_FILE": "/x/server.pem", "TLS_CA_FILE": "/x/ca.pem"}
        with mock.patch.dict(os.environ, env):
            self.assertFalse(run_server.tls_requested([], Path("nope")))
        with mock.patch.dict(os.environ, {"SSL": "yes"}):
            self.assertTrue(run_server.tls_requested([], Path("nope")))

    def test_orchestration_config(self):
        # An explicitly selected config can enable TLS itself.
        self.assertTrue(run_server.tls_requested([], self.ssl_config))
        self.assertFalse(run_server.tls_requested([], self.plain_config))


class TestCheckExtraArgs(unittest.TestCase):
    def setUp(self):
        for var in ("SSL", "TLS_CA_FILE", "REQUIRE_API_VERSION"):
            os.environ.pop(var, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.ssl_config = Path(self.tmp.name) / "basic-ssl.json"
        self.ssl_config.write_text('{"sslParams": {}}')

    tearDown = setUp

    def test_api_version(self):
        # The server rejects commands without an API version when the
        # deployment enables requireApiVersion.
        with mock.patch.dict(os.environ, {"REQUIRE_API_VERSION": "1"}):
            self.assertEqual(
                run_server.check_extra_args([], Path("nope")), " --apiVersion 1"
            )
        self.assertEqual(
            run_server.check_extra_args(["--require-api-version"], Path("nope")),
            " --apiVersion 1",
        )


class TestTlsCaFile(unittest.TestCase):
    def setUp(self):
        for var in ("SSL", "TLS_CA_FILE"):
            os.environ.pop(var, None)
        self.tmp = tempfile.TemporaryDirectory()
        self.ssl_config = Path(self.tmp.name) / "basic-ssl.json"
        self.ssl_config.write_text('{"sslParams": {}}')

    tearDown = setUp

    def test_no_tls_no_ca(self):
        self.assertEqual(run_server.tls_ca_file([], Path("nope")), "")

    def test_caller_ca(self):
        # get_orchestration_data substitutes the caller's CA into the config.
        with mock.patch.dict(os.environ, {"TLS_CA_FILE": "/my certs/ca.pem"}):
            self.assertEqual(
                run_server.tls_ca_file([], self.ssl_config), "/my certs/ca.pem"
            )

    def test_config_ca(self):
        # The ocsp family's configs anchor on their own committed CA, not
        # x509gen's.
        config = Path(self.tmp.name) / "ocsp.json"
        config.write_text(
            '{"sslParams": {"sslCAFile":'
            ' "ABSOLUTE_PATH_REPLACEMENT_TOKEN/.evergreen/ocsp/rsa/ca.pem"}}'
        )
        self.assertEqual(
            run_server.tls_ca_file([], config),
            f"{run_server.DRIVERS_TOOLS}/.evergreen/ocsp/rsa/ca.pem",
        )

    def test_x509gen_fallback(self):
        self.assertEqual(
            run_server.tls_ca_file([], self.ssl_config),
            f"{run_server.DRIVERS_TOOLS}/.evergreen/x509gen/ca.pem",
        )


class TestStartWindowsReject(unittest.TestCase):
    def test_windows_host_rejected(self):
        # A Windows host path cannot be a Linux container mount target.
        with mock.patch.object(run_server.sys, "platform", "win32"), mock.patch.object(
            run_server, "engine_command", return_value=["engine"]
        ), mock.patch.object(run_server, "require_daemon"), mock.patch.object(
            run_server, "build_image"
        ):
            with self.assertRaises(SystemExit) as cm:
                run_server.start("ubuntu22.04", [])
        self.assertIn("Windows", str(cm.exception))


class TestBootstrapMongosh(unittest.TestCase):
    def setUp(self):
        self.bin_dir = Path(tempfile.mkdtemp()) / "custom-binaries"
        self.bin_dir.mkdir()
        self.environ = mock.patch.dict(
            os.environ, {"MONGODB_BINARIES": str(self.bin_dir)}
        )
        self.environ.start()
        self.run = mock.patch.object(run_server.subprocess, "run")
        self.run.start()

    def tearDown(self):
        self.run.stop()
        self.environ.stop()
        shutil.rmtree(self.bin_dir.parent, ignore_errors=True)

    def test_installs_into_the_configured_directory(self):
        # The download extracts <root>/bin/mongosh, so --out is the binaries
        # directory itself and two components come off the member paths.
        def install(*args, **kwargs):
            (self.bin_dir / "mongosh").touch()

        run_server.subprocess.run.side_effect = install
        run_server.bootstrap_mongosh()
        (args, kwargs) = run_server.subprocess.run.call_args
        argv = args[0]
        self.assertEqual(argv[argv.index("--out") + 1], str(self.bin_dir))
        self.assertEqual(argv[argv.index("--strip-path-components") + 1], "2")
        self.assertEqual(kwargs["cwd"], str(run_server.DRIVERS_TOOLS / ".evergreen"))

    def test_skips_when_installed(self):
        (self.bin_dir / "mongosh").touch()
        run_server.bootstrap_mongosh()
        run_server.subprocess.run.assert_not_called()

    def test_recognizes_windows_executable(self):
        # The Windows download names the executable mongosh.exe, so the
        # check must recognize it.
        (self.bin_dir / "mongosh.exe").touch()
        run_server.bootstrap_mongosh()
        run_server.subprocess.run.assert_not_called()

    def test_windows_download_counts_as_installed(self):
        # A download that produces only mongosh.exe is still a success.
        def produce_exe(*args, **kwargs):
            (self.bin_dir / "mongosh.exe").touch()

        run_server.subprocess.run.side_effect = produce_exe
        run_server.bootstrap_mongosh()


class TestSalvageLogs(unittest.TestCase):
    def setUp(self):
        self.mo_home = Path(tempfile.mkdtemp())
        self.environ = mock.patch.dict(
            os.environ, {"MONGO_ORCHESTRATION_HOME": str(self.mo_home)}
        )
        self.environ.start()
        self.run = mock.patch.object(run_server, "run")
        self.run.start()

    def tearDown(self):
        self.run.stop()
        self.environ.stop()
        shutil.rmtree(self.mo_home, ignore_errors=True)

    def test_engine_failure_is_tolerated(self):
        # Stop must not fail when the container is gone: salvage is
        # best-effort by contract.
        run_server.run.return_value = mock.Mock(returncode=1)
        run_server.salvage_logs(["engine"])

    def test_empty_fetch_never_clobbers(self):
        # A failed or empty fetch keeps whatever an earlier mirror wrote.
        target = self.mo_home / "server.log"
        target.write_bytes(b"kept")
        run_server.run.return_value = mock.Mock(returncode=0, stdout=b"")
        run_server.salvage_logs(["engine"])
        self.assertEqual(target.read_bytes(), b"kept")

    def test_final_output_is_written(self):
        target = self.mo_home / "server.log"
        run_server.run.return_value = mock.Mock(returncode=0, stdout=b"final")
        run_server.salvage_logs(["engine"])
        self.assertEqual(target.read_bytes(), b"final")

    def test_only_logs_salvage(self):
        # The container's expansion copies hold container paths, so only the
        # runner logs salvage and start()'s rewritten expansions stay intact.
        saved = os.getcwd()
        tmp = Path(tempfile.mkdtemp())
        os.chdir(tmp)
        tools = mock.patch.object(run_server, "DRIVERS_TOOLS", tmp)
        tools.start()
        try:
            (tmp / "mo-expansion.sh").write_bytes(b"rewritten")
            (tmp / "mo-expansion.yml").write_bytes(b"rewritten")
            (tmp / "uri.txt").write_bytes(b"rewritten")
            run_server.run.return_value = mock.Mock(returncode=0, stdout=b"container")
            run_server.salvage_logs(["engine"])
            self.assertEqual((tmp / "mo-expansion.sh").read_bytes(), b"rewritten")
            self.assertEqual((tmp / "mo-expansion.yml").read_bytes(), b"rewritten")
            self.assertEqual((tmp / "uri.txt").read_bytes(), b"rewritten")
            self.assertEqual((self.mo_home / "server.log").read_bytes(), b"container")
            self.assertEqual(
                (self.mo_home / "docker-out.log").read_bytes(), b"container"
            )
        finally:
            os.chdir(saved)
            tools.stop()
            shutil.rmtree(tmp, ignore_errors=True)


class TestAbsolutizeTlsCertPaths(unittest.TestCase):
    def test_relative_paths_resolve(self):
        # Docker mounts need absolute targets, and the container's config
        # references the paths verbatim.
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp)
            (workdir / "server.pem").touch()
            env = {"TLS_PEM_KEY_FILE": "server.pem"}
            saved = os.getcwd()
            os.chdir(workdir)
            try:
                with mock.patch.dict(os.environ, env):
                    run_server.absolutize_tls_cert_paths(
                        ["--tls-ca-file", "ca.pem", "--tls-cert-key-file=/x/client.pem"]
                    )
                    self.assertEqual(
                        os.environ["TLS_PEM_KEY_FILE"], str(workdir / "server.pem")
                    )
                    self.assertEqual(os.environ["TLS_CA_FILE"], str(workdir / "ca.pem"))
                    self.assertEqual(os.environ["TLS_CERT_KEY_FILE"], "/x/client.pem")
            finally:
                os.chdir(saved)

    def test_unset_options_stay_unset(self):
        with mock.patch.dict(os.environ, {}):
            run_server.absolutize_tls_cert_paths([])
            self.assertNotIn("TLS_PEM_KEY_FILE", os.environ)
            self.assertNotIn("TLS_CA_FILE", os.environ)
            self.assertNotIn("TLS_CERT_KEY_FILE", os.environ)


class TestMainHelp(unittest.TestCase):
    def test_help_does_not_dispatch(self):
        # --help must not run lifecycle actions.
        with mock.patch.object(run_server, "stop") as stop, mock.patch.object(
            run_server, "start"
        ) as start, contextlib.redirect_stdout(io.StringIO()) as stdout:
            run_server.main(["run_server.py", "stop", "--docker", "--help"])
        stop.assert_not_called()
        start.assert_not_called()
        self.assertIn("usage", stdout.getvalue().lower())


class TestTlsCertFiles(unittest.TestCase):
    def test_env_flag_and_precedence(self):
        # get_options lets the environment override flags.
        env = {"TLS_PEM_KEY_FILE": "/x/server.pem", "TLS_CA_FILE": "/x/ca.pem"}
        self.assertEqual(
            run_server.tls_cert_files(
                ["--tls-pem-key-file=/y/server.pem", "--tls-ca-file", "/y/ca.pem"], env
            ),
            [Path("/x/server.pem"), Path("/x/ca.pem")],
        )

    def test_flag_forms(self):
        self.assertEqual(
            run_server.tls_cert_files(
                ["--tls-pem-key-file=/x/server.pem", "--tls-ca-file", "/x/ca.pem"], {}
            ),
            [Path("/x/server.pem"), Path("/x/ca.pem")],
        )
        self.assertEqual(
            run_server.tls_cert_files(["--tls-cert-key-file=/x/client.pem"], {}),
            [Path("/x/client.pem")],
        )

    def test_cert_key_env_wins_over_flag(self):
        # The cert-key option follows the same env-first precedence as the
        # other two, or the mount would keep the relative flag value.
        env = {"TLS_CERT_KEY_FILE": "/x/client.pem"}
        self.assertEqual(
            run_server.tls_cert_files(["--tls-cert-key-file=rel/client.pem"], env),
            [Path("/x/client.pem")],
        )

    def test_unset_options_resolve_to_nothing(self):
        self.assertEqual(run_server.tls_cert_files([], {}), [])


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
            run_server.aws_forward_args([], env),
            [
                "-e",
                "AWS_ACCESS_KEY_ID",
                "-e",
                "AWS_SECRET_ACCESS_KEY",
                "-e",
                "AWS_SESSION_TOKEN",
            ],
        )

    def test_version_flag_decides_without_the_variable(self):
        # MONGODB_VERSION overrides --version in the container, so the flag
        # decides only when the variable is unset.
        env = {"AWS_ACCESS_KEY_ID": "key", "AWS_SECRET_ACCESS_KEY": "secret"}
        self.assertEqual(
            run_server.aws_forward_args(["--version", "latest-build"], env),
            ["-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY"],
        )
        self.assertEqual(run_server.aws_forward_args(["--version=4.2"], env), [])
        self.assertEqual(
            run_server.aws_forward_args(
                ["--version", "4.2"],
                {
                    "MONGODB_VERSION": "latest-build",
                    "AWS_ACCESS_KEY_ID": "key",
                    "AWS_SECRET_ACCESS_KEY": "secret",
                },
            ),
            ["-e", "AWS_ACCESS_KEY_ID", "-e", "AWS_SECRET_ACCESS_KEY"],
        )

    def test_published_versions_forward_nothing(self):
        self.assertEqual(
            run_server.aws_forward_args([], {"MONGODB_VERSION": "4.2"}), []
        )


class TestMirrorFile(unittest.TestCase):
    def test_missing_file_is_fatal(self):
        # Every mirrored file exists after a successful start, so a missing
        # one means the run broke and mirror_file must exit, not skip.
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
