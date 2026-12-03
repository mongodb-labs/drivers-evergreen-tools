"""Tests for mongodl signature verification, invoked by test-cli.sh."""

import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path

import mongodl
from server_artifacts import GpgEnvironmentError, _gpg_path, _verify_gpg_signature

# TODO (DRIVERS-3666): remove the amazon2023 skip markers and
# Amazon2023HostTest once DEVPROD-44314 ships full gnupg2.
IS_AMAZON2023 = mongodl._is_amazon2023_host()
# amazon2023 images still on gnupg2-minimal (no gpg-agent) cannot verify.
GPG_CANNOT_VERIFY = IS_AMAZON2023 and shutil.which("gpg-agent") is None


def _write_archive(directory):
    archive = Path(directory) / "archive.tgz"
    archive.write_bytes(b"an archive body")
    return archive


@unittest.skipIf(GPG_CANNOT_VERIFY, "amazon2023 hosts cannot verify signatures")
class VerifySignatureRejectionTest(unittest.TestCase):
    """A working gpg must reject signatures it cannot trust."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        assert (
            shutil.which("gpg") is not None
        ), "gpg must be installed on test hosts; install the full gnupg2 package"

    def test_garbage_signature_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = _write_archive(tmp)
            with self.assertRaises(ValueError):
                _verify_gpg_signature("gpg", archive, b"not really a signature")

    def test_unpinned_key_signature_rejected(self):
        # Temporary paths are spelled with _gpg_path, since the MSYS/Cygwin
        # gpg on the Windows hosts treats native paths as relative.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            archive = _write_archive(work)
            gpg_home = work / "gpg"
            gpg_home.mkdir()
            gpg_home.chmod(0o700)
            gpg = [
                "gpg",
                "--homedir",
                _gpg_path(gpg_home),
                "--batch",
                "--pinentry-mode",
                "loopback",
                "--passphrase",
                "",
            ]
            subprocess.run(
                [*gpg, "--quick-gen-key", "unpinned-test-key"],
                check=True,
                capture_output=True,
            )
            sig = work / "archive.tgz.sig"
            subprocess.run(
                [*gpg, "--output", _gpg_path(sig), "--detach-sign", _gpg_path(archive)],
                check=True,
                capture_output=True,
            )
            with self.assertRaises(ValueError):
                _verify_gpg_signature("gpg", archive, sig.read_bytes())

    def test_deep_tmpdir_signature_rejected(self):
        # A deep $TMPDIR must not push the gpg home's sockets past the
        # AF_UNIX sun_path buffer (108 bytes on Linux and Cygwin, 104 on
        # macOS), or the key import fails with a GpgEnvironmentError
        # (DRIVERS-3663).
        with tempfile.TemporaryDirectory() as tmp:
            deep = Path(tmp) / ("d" * 100)
            deep.mkdir()
            archive = _write_archive(deep)
            old_tempdir = tempfile.tempdir
            tempfile.tempdir = str(deep)
            try:
                with self.assertRaises(ValueError):
                    _verify_gpg_signature("gpg", archive, b"not really a signature")
            finally:
                tempfile.tempdir = old_tempdir


class Amazon2023HostTest(unittest.TestCase):
    """amazon2023 images ship gnupg2-minimal, which cannot verify."""

    @unittest.skipUnless(
        GPG_CANNOT_VERIFY, "only meaningful on amazon2023 hosts without gpg-agent"
    )
    def test_verification_raises_gpg_environment_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = _write_archive(tmp)
            with self.assertRaises(GpgEnvironmentError):
                _verify_gpg_signature("gpg", archive, b"not really a signature")


class _FakeDownloadedFile:
    def __init__(self, path):
        self.path = path


class _FakeCache:
    def __init__(self, path):
        self._path = path

    def download_file(self, url):
        return _FakeDownloadedFile(self._path)


class VerificationToleranceTest(unittest.TestCase):
    """
    _dl_component tolerates GpgEnvironmentError on amazon2023 (with a
    DEVPROD-44314 note), fails it fast elsewhere, and retries other errors.
    """

    def setUp(self):
        self.saved = (
            mongodl.verify_latest_build,
            mongodl._latest_build_url,
            mongodl._is_amazon2023_host,
            mongodl._expand_archive,
            mongodl.time.sleep,
        )
        mongodl._latest_build_url = lambda *args, **kwargs: (
            "http://x/archive.tgz",
            "http://x/archive.tgz.sig",
        )
        mongodl._expand_archive = lambda *args, **kwargs: None
        mongodl.time.sleep = lambda seconds: None

    def tearDown(self):
        (
            mongodl.verify_latest_build,
            mongodl._latest_build_url,
            mongodl._is_amazon2023_host,
            mongodl._expand_archive,
            mongodl.time.sleep,
        ) = self.saved

    def _drive(self, error, amazon_host, expect_raise):
        """Drive _dl_component with an always-raising verifier and return the attempt count."""
        attempts = []

        def verify(archive, sig_url):
            attempts.append(1)
            raise error

        mongodl.verify_latest_build = verify
        mongodl._is_amazon2023_host = lambda: amazon_host
        with tempfile.TemporaryDirectory() as tmp:
            raised = None
            try:
                mongodl._dl_component(
                    cache=_FakeCache(Path(tmp) / "archive.tgz"),
                    out_dir=Path(tmp),
                    version="latest-build",
                    target="amazon2023",
                    arch="x86_64",
                    edition="enterprise",
                    component="archive",
                    pattern=None,
                    strip_components=0,
                    test=True,
                    no_download=False,
                    latest_build_branch=None,
                    download_url=None,
                    retries=5,
                )
            except type(error) as raised_exc:
                raised = raised_exc
        if expect_raise:
            self.assertIsNotNone(raised, "expected the error to propagate")
        return attempts

    def test_amazon_host_tolerates_gpg_environment_error(self):
        with self.assertLogs("mongodl", level="WARNING") as logs:
            attempts = self._drive(
                GpgEnvironmentError("no agent"),
                amazon_host=True,
                expect_raise=False,
            )
        self.assertEqual(len(attempts), 1)
        self.assertTrue(
            any("DEVPROD-44314" in line for line in logs.output),
            f"no DEVPROD-44314 note in {logs.output}",
        )

    def test_amazon_host_retries_bad_signatures(self):
        attempts = self._drive(
            ValueError("bad signature"),
            amazon_host=True,
            expect_raise=True,
        )
        self.assertEqual(len(attempts), 6)

    def test_gpg_environment_error_fails_fast_on_other_hosts(self):
        attempts = self._drive(
            GpgEnvironmentError("no agent"),
            amazon_host=False,
            expect_raise=True,
        )
        self.assertEqual(len(attempts), 1)

    def test_other_hosts_retry_other_errors(self):
        attempts = self._drive(
            ValueError("bad download"),
            amazon_host=False,
            expect_raise=True,
        )
        self.assertEqual(len(attempts), 6)


class LatestBuildNotFoundTest(unittest.TestCase):
    """A 404 for a latest/latest-build artifact is permanent: fail fast, no retry."""

    def setUp(self):
        self.saved = (
            mongodl._latest_build_url,
            mongodl._expand_archive,
            mongodl.time.sleep,
        )
        mongodl._latest_build_url = lambda *args, **kwargs: (
            "http://x/archive.tgz",
            "http://x/archive.tgz.sig",
        )
        mongodl._expand_archive = lambda *args, **kwargs: None
        mongodl.time.sleep = lambda seconds: None

    def tearDown(self):
        (
            mongodl._latest_build_url,
            mongodl._expand_archive,
            mongodl.time.sleep,
        ) = self.saved

    def _drive(self, error, retries):
        """Drive _dl_component with an always-raising cache and return the attempts and message."""
        attempts = []

        def download_file(url):
            attempts.append(1)
            raise error

        cache = _FakeCache(Path("unused"))
        cache.download_file = download_file
        message = None
        with tempfile.TemporaryDirectory() as tmp:
            try:
                mongodl._dl_component(
                    cache=cache,
                    out_dir=Path(tmp),
                    version="latest",
                    target="debian11",
                    arch="x86_64",
                    edition="enterprise",
                    component="archive",
                    pattern=None,
                    strip_components=0,
                    test=True,
                    no_download=False,
                    latest_build_branch=None,
                    download_url=None,
                    retries=retries,
                )
            except Exception as raised_exc:
                message = str(raised_exc)
        return attempts, message

    @staticmethod
    def _download_error(code):
        """Build the error Cache.download_file raises for an HTTP failure."""
        cause = urllib.error.HTTPError(
            "http://x/archive.tgz", code, "failure", {}, None
        )
        error = RuntimeError("Failed to download [http://x/archive.tgz]")
        error.__cause__ = cause
        return error

    def test_missing_latest_build_fails_fast(self):
        attempts, message = self._drive(self._download_error(404), retries=5)
        self.assertEqual(len(attempts), 1, "a 404 must not be retried")
        self.assertIn("No latest build is published", message)
        self.assertIn("debian11-x86_64", message)
        self.assertIn("mongodb-mongo-master-nightly", message)

    def test_latest_build_retries_other_errors(self):
        attempts, message = self._drive(self._download_error(500), retries=5)
        self.assertEqual(len(attempts), 6, "non-404 errors keep the retry budget")
        self.assertIn("Failed to download", message)


class RefreshFullJsonRetryTest(unittest.TestCase):
    """refresh_full_json retries a failed full.json download (DRIVERS-3676)."""

    def setUp(self):
        self.saved_sleep = mongodl.time.sleep
        mongodl.time.sleep = lambda seconds: None
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = mongodl.Cache.open_in(Path(self.tmp.name))

    def tearDown(self):
        mongodl.time.sleep = self.saved_sleep
        self.cache.db._db.close()  # Windows cannot delete an open data.db file
        self.tmp.cleanup()

    def _fail_times(self, failures):
        """Make download_file fail `failures` times, then report a cache hit."""
        attempts = []

        def download_file(url):
            attempts.append(url)
            if len(attempts) <= failures:
                raise RuntimeError(f"Failed to download [{url}]")
            return mongodl.DownloadResult(False, Path(self.tmp.name) / "full.json")

        self.cache.download_file = download_file
        return attempts

    def test_retries_until_success(self):
        attempts = self._fail_times(2)
        self.cache.refresh_full_json(retries=5)
        self.assertEqual(len(attempts), 3)

    def test_raises_when_retries_run_out(self):
        attempts = self._fail_times(10)
        with self.assertRaises(RuntimeError):
            self.cache.refresh_full_json(retries=2)
        self.assertEqual(len(attempts), 3)

    def test_zero_retries_tries_once(self):
        attempts = self._fail_times(1)
        with self.assertRaises(RuntimeError):
            self.cache.refresh_full_json(retries=0)
        self.assertEqual(len(attempts), 1)


class RedactCredentialsTest(unittest.TestCase):
    """Display redaction drops query-string credentials from arbitrary URLs."""

    def test_aws_presigned_url(self):
        url = "https://s3.amazonaws.com/bucket/archive.tgz?X-Amz-Signature=SECRET"
        self.assertEqual(
            mongodl._redact_credentials(url),
            "https://s3.amazonaws.com/bucket/archive.tgz",
        )

    def test_non_aws_credentialed_url(self):
        # Azure-style SAS parameters are not AWS presign parameters, and the
        # safe redaction is dropping the whole query.
        url = "https://blob.core.windows.net/d/nightly's/mongodb.tgz?sv=x&sig=SECRET"
        self.assertEqual(
            mongodl._redact_credentials(url),
            "https://blob.core.windows.net/d/nightly's/mongodb.tgz",
        )

    def test_queryless_and_no_download_urls_are_untouched(self):
        url = "https://downloads.example.com/linux/mongodb.tgz"
        self.assertEqual(mongodl._redact_credentials(url), url)


if __name__ == "__main__":
    unittest.main()
