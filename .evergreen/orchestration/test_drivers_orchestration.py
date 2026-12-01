"""Unit tests for drivers_orchestration helpers. Run with:
python -m unittest test_drivers_orchestration -v
"""

import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "docker"))
import drivers_orchestration
import mongodb_runner
import otel
import run_server
from otel import (
    OTEL_EXTERNAL_TRACING_JSON,
    OTEL_SAMPLING_JSON,
    _version_from_mongod_output,
    handle_otel_config,
    normalize_path,
    validate_otel_opts,
)

EXPECTED_PARAMS = {
    "featureFlagOtelTraceSampling": "true",
    "openTelemetryTracingSampling": OTEL_SAMPLING_JSON,
    "openTelemetryExternalTracing": OTEL_EXTERNAL_TRACING_JSON,
    "openTelemetryTracingFileFlushCount": 1,
}


class TestArchiveMongodlArgs(unittest.TestCase):
    def setUp(self):
        os.environ.pop("MONGODB_DOWNLOAD_URL", None)

    tearDown = setUp

    def test_resolves_version_without_url(self):
        self.assertEqual(
            drivers_orchestration.archive_mongodl_args("--out /binaries", "latest"),
            "--out /binaries --version latest",
        )

    def test_url_overrides_version_resolution(self):
        url = (
            "https://downloads.example.com/linux/"
            "mongodb-linux-x86_64-enterprise-ubuntu2204-latest.tgz"
            "?X-Amz-Signature=SECRET"
        )
        with mock.patch.dict(os.environ, {"MONGODB_DOWNLOAD_URL": url}):
            args = drivers_orchestration.archive_mongodl_args(
                "--out /binaries", "latest"
            )
        self.assertNotIn("--version", args)
        self.assertIn(f"--download-url {url}", args)
        # The URL must survive the shlex.split round-trip as a single token.
        tokens = shlex.split(args)
        self.assertIn("--download-url", tokens)
        self.assertEqual(tokens[tokens.index("--download-url") + 1], url)


class TestHandleOtelConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.otel_root = Path(self._tmp.name) / "otel"

    def tearDown(self):
        self._tmp.cleanup()

    def assert_member(self, params, port):
        for key, value in EXPECTED_PARAMS.items():
            self.assertEqual(params["setParameter"][key], value)
        trace_dir = params["setParameter"]["opentelemetryTraceDirectory"]
        self.assertEqual(trace_dir, normalize_path(self.otel_root / str(port)))
        self.assertTrue((self.otel_root / str(port)).is_dir())

    def test_standalone(self):
        data = {
            "name": "mongod",
            "procParams": {"ipv6": True, "bind_ip": "127.0.0.1,::1", "port": 27017},
        }
        handle_otel_config(data, self.otel_root)
        self.assert_member(data["procParams"], 27017)

    def test_replica_set(self):
        data = {
            "id": "repl0",
            "members": [
                {"procParams": {"ipv6": True, "port": 27017}, "rsParams": {}},
                {"procParams": {"ipv6": True, "port": 27018}, "rsParams": {}},
            ],
        }
        handle_otel_config(data, self.otel_root)
        for member, port in zip(data["members"], (27017, 27018)):
            self.assert_member(member["procParams"], port)

    def test_sharded_cluster_includes_routers(self):
        data = {
            "id": "shard_cluster_1",
            "shards": [
                {
                    "id": "sh01",
                    "shardParams": {
                        "members": [
                            {
                                "procParams": {
                                    "ipv6": True,
                                    "shardsvr": True,
                                    "port": 27217,
                                }
                            }
                        ]
                    },
                }
            ],
            "routers": [
                {"ipv6": True, "bind_ip": "127.0.0.1,::1", "port": 27017},
            ],
        }
        handle_otel_config(data, self.otel_root)
        self.assert_member(
            data["shards"][0]["shardParams"]["members"][0]["procParams"], 27217
        )
        self.assert_member(data["routers"][0], 27017)

    def test_preserves_existing_set_parameter(self):
        data = {
            "name": "mongod",
            "procParams": {
                "ipv6": True,
                "port": 27017,
                "setParameter": {"enableTestCommands": 1},
            },
        }
        handle_otel_config(data, self.otel_root)
        self.assertEqual(data["procParams"]["setParameter"]["enableTestCommands"], 1)
        self.assert_member(data["procParams"], 27017)

    def test_conflicting_otel_settings_raise(self):
        # A config that already enables another OTel exporter (e.g. the HTTP
        # endpoint) would only fail at server startup; fail fast instead.
        data = {
            "name": "mongod",
            "procParams": {
                "ipv6": True,
                "port": 27017,
                "setParameter": {"opentelemetryHttpEndpoint": "localhost:4318"},
            },
        }
        with self.assertRaisesRegex(ValueError, "opentelemetryHttpEndpoint"):
            handle_otel_config(data, self.otel_root)

    def test_disabled_tracing_feature_flag_raises(self):
        # featureFlagTracing=false starts fine but silently exports no spans:
        # the server requires it alongside featureFlagOtelTraceSampling.
        data = {
            "name": "mongod",
            "procParams": {
                "ipv6": True,
                "port": 27017,
                "setParameter": {"featureFlagTracing": False},
            },
        }
        with self.assertRaisesRegex(ValueError, "featureFlagTracing"):
            handle_otel_config(data, self.otel_root)

    def test_missing_port_raises(self):
        data = {"name": "mongod", "procParams": {"ipv6": True}}
        with self.assertRaises(ValueError):
            handle_otel_config(data, self.otel_root)

    def test_no_recognizable_members_raises(self):
        # A config the traversal cannot recognize must fail loudly rather
        # than exporting OTEL_TRACE_DIR with nothing instrumented.
        data = {"name": "mongod", "procParams": {"port": 27017}}
        with self.assertRaisesRegex(ValueError, "no cluster members"):
            handle_otel_config(data, self.otel_root)

    def test_scalar_lists_are_tolerated(self):
        # Lists of scalars in custom configs must not crash the traversal.
        data = {
            "name": "mongod",
            "labels": ["a", "b", 3],
            "procParams": {"ipv6": True, "port": 27017},
        }
        handle_otel_config(data, self.otel_root)
        self.assert_member(data["procParams"], 27017)

    def test_sampling_json_is_valid_and_pinned(self):
        # defaultSampling carries its own tokenBucketRateLimit per the server
        # IDL (trace_sampling_parameters.idl); it must be raised alongside
        # samplingFactor or internally-initiated spans are still capped at
        # the default 10-burst.
        parsed = json.loads(OTEL_SAMPLING_JSON)
        self.assertEqual(parsed["defaultSampling"]["samplingFactor"], 1.0)
        self.assertEqual(
            parsed["defaultSampling"]["tokenBucketRateLimit"],
            {"refillRate": 1000.0, "maxTokens": 1000},
        )

    def test_external_tracing_json_is_valid_and_pinned(self):
        # openTelemetryExternalTracing is a separate top-level setParameter
        # from openTelemetryTracingSampling on the server (verified against
        # a 9.0 build via getParameter "*"); it is NOT a nested "external"
        # field inside openTelemetryTracingSampling.
        parsed = json.loads(OTEL_EXTERNAL_TRACING_JSON)
        self.assertEqual(
            parsed["tokenBucketRateLimit"],
            {"refillRate": 1000.0, "maxTokens": 1000},
        )


def make_opts(**kwargs):
    defaults = {
        "otel": True,
        "version": "latest",
        "local_atlas": False,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class TestValidateOtelOpts(unittest.TestCase):
    def setUp(self):
        os.environ.pop("DOCKER_RUNNING", None)
        os.environ.pop("OTEL_TRACE_DIR_SHARED", None)
        # The suite must not depend on the host OS: default to linux (the
        # platform gate passes); the non-Linux tests override to darwin.
        platform_patch = mock.patch.object(otel, "PLATFORM", "linux")
        platform_patch.start()
        self.addCleanup(platform_patch.stop)

    tearDown = setUp

    def test_noop_when_otel_unset(self):
        # Must not raise even in an otherwise-invalid combination.
        validate_otel_opts(make_opts(otel=False, version="4.2", local_atlas=True))

    def test_nightly_aliases_allowed(self):
        validate_otel_opts(make_opts(version="latest"))
        validate_otel_opts(make_opts(version="latest-build"))

    def test_aliases_pass_through_to_binary_probe(self):
        # Aliases are not decided here: the authoritative gate is
        # check_mongod_version() on the downloaded binary.
        for version in ("rapid", "latest-release", "latest-stable"):
            validate_otel_opts(make_opts(version=version))

    def test_90_and_above_allowed(self):
        validate_otel_opts(make_opts(version="9.0"))
        validate_otel_opts(make_opts(version="10.1"))

    def test_below_90_rejected(self):
        for version in ("4.2", "8.0", "8.2"):
            with self.assertRaisesRegex(ValueError, "9.0"):
                validate_otel_opts(make_opts(version=version))

    def test_bare_major_version_below_90_rejected(self):
        with self.assertRaisesRegex(ValueError, "9.0"):
            validate_otel_opts(make_opts(version="8"))

    def test_bare_major_version_90_allowed(self):
        validate_otel_opts(make_opts(version="9"))

    def test_v_prefixed_perf_aliases_rejected(self):
        # mongodl resolves these to 6.0.x / 8.0.x servers.
        for version in ("v6.0-perf", "v8.0-perf"):
            with self.assertRaisesRegex(ValueError, "9.0"):
                validate_otel_opts(make_opts(version=version))

    def test_v_prefixed_90_allowed(self):
        validate_otel_opts(make_opts(version="v9.0"))

    def test_docker_running_rejected(self):
        os.environ["DOCKER_RUNNING"] = "true"
        with self.assertRaisesRegex(ValueError, "DOCKER_RUNNING"):
            validate_otel_opts(make_opts())

    def test_docker_running_allowed_with_shared_trace_dir(self):
        os.environ["DOCKER_RUNNING"] = "true"
        os.environ["OTEL_TRACE_DIR_SHARED"] = "1"
        validate_otel_opts(make_opts())

    def test_shared_trace_dir_does_not_bypass_other_gates(self):
        os.environ["DOCKER_RUNNING"] = "true"
        os.environ["OTEL_TRACE_DIR_SHARED"] = "1"
        with self.assertRaisesRegex(ValueError, "local-atlas"):
            validate_otel_opts(make_opts(local_atlas=True))
        with self.assertRaisesRegex(ValueError, "9.0"):
            validate_otel_opts(make_opts(version="8.0"))

    def test_shared_trace_dir_is_noop_without_docker_running(self):
        os.environ["OTEL_TRACE_DIR_SHARED"] = "1"
        validate_otel_opts(make_opts())

    def test_non_linux_native_rejected(self):
        # The OTel file exporter needs a Linux server; on a non-Linux host,
        # run it in a container instead.
        with mock.patch.object(otel, "PLATFORM", "darwin"):
            with self.assertRaisesRegex(ValueError, "Linux server"):
                validate_otel_opts(make_opts())

    def test_non_linux_shared_container_allowed(self):
        os.environ["DOCKER_RUNNING"] = "true"
        os.environ["OTEL_TRACE_DIR_SHARED"] = "1"
        with mock.patch.object(otel, "PLATFORM", "darwin"):
            validate_otel_opts(make_opts())

    def test_platform_gate_runs_after_other_gates(self):
        with mock.patch.object(otel, "PLATFORM", "darwin"):
            with self.assertRaisesRegex(ValueError, "local-atlas"):
                validate_otel_opts(make_opts(local_atlas=True))
            with self.assertRaisesRegex(ValueError, "9.0"):
                validate_otel_opts(make_opts(version="8.0"))

    def test_local_atlas_rejected(self):
        with self.assertRaisesRegex(ValueError, "local-atlas"):
            validate_otel_opts(make_opts(local_atlas=True))

    def test_not_probed_when_otel_unset(self):
        # existing-binaries probing must not run when otel is off.
        validate_otel_opts(make_opts(otel=False, existing_binaries_dir="/nonexistent"))

    def test_version_string_gate_skipped_with_existing_binaries(self):
        # The requested version is not what runs; the binary probe decides.
        validate_otel_opts(make_opts(version="8.0", existing_binaries_dir="/some/dir"))


class TestVersionFromMongodOutput(unittest.TestCase):
    def test_parses_real_output_shape(self):
        output = (
            "db version v9.1.0\n"
            'Build Info: {"version": "9.1.0", "openSSLVersion": '
            '"OpenSSL 1.1.1k  FIPS 25 Mar 2021"}\n'
        )
        self.assertEqual(_version_from_mongod_output(output), (9, 1))

    def test_does_not_match_other_numbers(self):
        # OpenSSL versions, distro strings etc. must not be picked up.
        self.assertIsNone(
            _version_from_mongod_output("OpenSSL 1.1.1k\ndistmod: rhel88\n")
        )


class TestMongodbRunnerHost(unittest.TestCase):
    def start_and_capture(self, data, topology):
        """Run start_mongodb_runner against a fake runner process.

        Returns the config handed to the runner and the URI it rendered, so
        tests assert on the real hand-off point.
        """
        with tempfile.TemporaryDirectory() as tmp:
            captured = {}

            class FakeProc:
                stdout = iter(())
                returncode = 0

                def wait(self):
                    return 0

            def fake_popen(cmd, **kwargs):
                # cmd is a list on posix and a string on win32; read the config
                # from its known path instead of parsing cmd.
                config = json.loads((Path(tmp) / "config.json").read_text())
                captured["config"] = config
                cluster_file = Path(config["runnerDir"]) / f"m-{config['id']}.json"
                # The runner derives every advertised host from config["host"],
                # so render the fake output from it too: the URI assertions
                # then verify the configured host's pass-through.
                cluster_file.write_text(
                    json.dumps(
                        {"connectionString": f"mongodb://{config['host']}:27017/"}
                    )
                )
                return FakeProc()

            opts = SimpleNamespace(
                mongo_orchestration_home=tmp,
                mongodb_binaries=tmp,
                version="8.0",
                topology=topology,
                auth=False,
            )
            with unittest.mock.patch.object(
                mongodb_runner, "_install_mongodb_runner", return_value="/fake/runner"
            ), unittest.mock.patch.object(
                mongodb_runner.subprocess, "Popen", side_effect=fake_popen
            ), unittest.mock.patch.object(mongodb_runner, "TMPDIR", Path(tmp)):
                uri = mongodb_runner.start_mongodb_runner(opts, data)
            return captured["config"], uri

    def test_runner_config_advertises_localhost(self):
        """Non-sharded deployments must advertise localhost, not 127.0.0.1.

        Driver SDAM and DNS seedlist tests assume the loopback name.
        """
        config, uri = self.start_and_capture({}, "standalone")
        self.assertEqual(config["host"], "localhost")
        self.assertEqual(uri, "mongodb://localhost:27017/")

    def test_runner_config_pins_config_server_to_ipv4_loopback(self):
        """Only the config server shard may pin 127.0.0.1.

        Since 8.4.5 the runner applies host to the config server too: a
        mongos pins the first address "localhost" resolves to (::1 here),
        which an IPv4-only config server does not listen on, so start hangs
        (DRIVERS-3720). The per-shard override restores the carve-out.
        """
        data = {
            "shards": [
                {
                    "shardParams": {
                        "members": [{"procParams": {"shardsvr": True, "port": 27217}}]
                    }
                }
            ],
            "routers": [{"port": 27017}],
        }
        config, _ = self.start_and_capture(data, "sharded_cluster")
        self.assertEqual(config["topology"], "sharded")
        self.assertEqual(config["host"], "localhost")
        self.assertEqual(config["shards"][0]["host"], "127.0.0.1")
        self.assertNotIn("host", config["shards"][1])


class TestHandleProcParamsStripsLogPath(unittest.TestCase):
    """The runner bridge must not translate `logpath` into a --logpath arg.

    The runner follows the server's output (or its own logDir) for the listener
    line, and --logpath diverts that stream, so the start waits forever
    (DRIVERS-3748). The logpath key is a mongo-orchestration config-file key
    that handle_docker_config injects on routers for the fallback path. It must
    not leak into mongosArgs.
    """

    def test_logpath_param_is_not_translated_to_an_arg(self):
        args = []
        mongodb_runner._handle_proc_params({"logpath": "/tmp/mongodb-27017.log"}, args)
        self.assertNotIn("--logpath", args)
        self.assertNotIn("/tmp/mongodb-27017.log", args)

    def test_other_params_still_translate(self):
        # Guard against over-stripping: everything but logpath passes through.
        # (enableTestCommands=true is appended unconditionally.)
        args = []
        mongodb_runner._handle_proc_params(
            {"logpath": "/tmp/x.log", "slowThreshold": 300}, args
        )
        self.assertEqual(
            args,
            ["--slowThreshold", "300", "--setParameter", "enableTestCommands=true"],
        )

    def test_docker_router_logpath_never_reaches_mongos_args(self):
        # The end-to-end shape handle_docker_config produces in container mode.
        data = {
            "shards": [
                {
                    "shardParams": {
                        "members": [{"procParams": {"shardsvr": True, "port": 27217}}]
                    }
                }
            ],
            "routers": [
                {
                    "port": 27017,
                    "ipv6": False,
                    "bind_ip": "0.0.0.0,::1",
                    "logpath": "/tmp/mongodb-27017.log",
                }
            ],
        }
        config = mongodb_runner._get_cluster_options(
            data, SimpleNamespace(topology="sharded_cluster"), static=True
        )
        mongos_args = config["mongosArgs"][0]
        self.assertNotIn("--logpath", mongos_args)
        self.assertNotIn("/tmp/mongodb-27017.log", mongos_args)
        # The neighboring docker adjustments still translate.
        self.assertEqual(mongos_args[0:2], ["--port", "27017"])
        self.assertIn("--bind_ip", mongos_args)


class TestHandleDockerConfigWipesStaleDbPaths(unittest.TestCase):
    """Docker mode reuses fixed per-port dbpaths under /tmp across runs. A
    --shardsvr mongod with persisted data waits for its recorded config server
    before listening, so a stale dbpath blocks every later sharded start
    (DRIVERS-3748). The paths are ephemeral scratch, and each start wipes them.
    """

    PORT = 27999  # outside the runner's fixed sharded range (27217-27219)

    def setUp(self):
        self.dbpath = Path(f"/tmp/mongo-{self.PORT}")

    def tearDown(self):
        shutil.rmtree(self.dbpath, ignore_errors=True)

    def _config(self):
        return {
            "shards": [
                {
                    "shardParams": {
                        "members": [
                            {
                                "procParams": {
                                    "ipv6": True,
                                    "shardsvr": True,
                                    "port": self.PORT,
                                }
                            }
                        ]
                    }
                }
            ]
        }

    def test_stale_dbpath_content_is_wiped(self):
        # Simulate a previous run: a dbpath carrying a prior cluster's state.
        self.dbpath.mkdir(parents=True, exist_ok=True)
        (self.dbpath / "WiredTiger").write_text("stale cluster identity")

        drivers_orchestration.handle_docker_config(self._config())

        self.assertFalse(
            (self.dbpath / "WiredTiger").exists(), "stale dbpath was not wiped"
        )
        self.assertTrue(self.dbpath.is_dir())

    def test_fresh_dbpath_is_still_created(self):
        shutil.rmtree(self.dbpath, ignore_errors=True)
        data = self._config()

        drivers_orchestration.handle_docker_config(data)

        self.assertTrue(self.dbpath.is_dir())
        # The neighboring docker adjustments still apply.
        member = data["shards"][0]["shardParams"]["members"][0]["procParams"]
        self.assertEqual(member["bind_ip"], "0.0.0.0,::1")
        self.assertFalse(member["ipv6"])


class TestDockerDispatch(unittest.TestCase):
    """--docker / USE_DOCKER / the OTEL auto-switch on a non-Linux host route
    main() into the docker flow (docker/run_server.py), which owns the image
    parsing and the container lifecycle. The native orchestration flow is
    untouched.
    """

    def setUp(self):
        docker_dir = str(Path(__file__).resolve().parent.parent / "docker")
        if docker_dir not in sys.path:
            sys.path.insert(0, docker_dir)
        os.environ.pop("DOCKER_RUNNING", None)
        os.environ.pop("USE_DOCKER", None)

    def tearDown(self):
        os.environ.pop("DOCKER_RUNNING", None)
        os.environ.pop("USE_DOCKER", None)

    def test_run_with_docker_delegates_to_run_server_start(self):
        with mock.patch.object(sys, "argv", ["prog", "run", "--docker", "rhel8"]):
            with mock.patch.object(run_server, "start") as start:
                drivers_orchestration.main()
        start.assert_called_once_with("rhel8", [])

    def test_use_docker_selects_the_docker_flow(self):
        with mock.patch.dict(os.environ, {"USE_DOCKER": "rhel8"}), mock.patch.object(
            sys, "argv", ["prog", "run"]
        ), mock.patch.object(run_server, "start") as start:
            drivers_orchestration.main()
        start.assert_called_once_with("rhel8", [])

    def test_otel_flag_enables_docker_off_linux(self):
        with mock.patch.object(otel, "PLATFORM", "darwin"), mock.patch.object(
            sys, "argv", ["prog", "run", "--otel"]
        ), mock.patch.object(run_server, "start") as start:
            drivers_orchestration.main()
        start.assert_called_once_with("ubuntu22.04", ["--otel"])

    def test_recursion_guard_inside_the_container(self):
        with mock.patch.dict(os.environ, {"DOCKER_RUNNING": "true"}), mock.patch.object(
            sys, "argv", ["prog", "run", "--docker", "rhel8"]
        ), mock.patch.object(run_server, "start") as start:
            with self.assertRaises(ValueError):
                drivers_orchestration.main()
        start.assert_not_called()

    def test_native_flow_untouched_without_docker(self):
        with mock.patch.object(sys, "argv", ["prog", "run"]), mock.patch.object(
            drivers_orchestration, "run"
        ) as run, mock.patch.object(
            drivers_orchestration.subprocess, "run"
        ), mock.patch.object(run_server, "start") as start:
            drivers_orchestration.main()
        run.assert_called_once()
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
