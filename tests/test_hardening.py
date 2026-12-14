"""Hardening: TLS floor, registry host match, and catalog paths without .. segments."""
import ssl
import unittest
from pathlib import Path
from unittest import mock

import mirror


class Hardening(unittest.TestCase):
    def test_tls_context_requires_tls_1_2(self):
        checked = mirror.tls_context()
        self.assertEqual(checked.minimum_version, ssl.TLSVersion.TLSv1_2)
        open_ctx = mirror.tls_context(verify=False)
        self.assertEqual(open_ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertFalse(open_ctx.check_hostname)
        self.assertEqual(open_ctx.verify_mode, ssl.CERT_NONE)

    def test_safe_path_keeps_a_normal_file_and_rejects_dotdot(self):
        path = Path("images.txt")
        self.assertEqual(mirror.safe_path(path), path)
        self.assertEqual(mirror.safe_path("/tmp/mirror/images.txt"), Path("/tmp/mirror/images.txt"))
        self.assertEqual(mirror.safe_path("./Containerfile"), Path("Containerfile"))
        self.assertEqual(mirror.safe_path("dir/./x"), Path("dir/x"))
        for bad in ("../etc/passwd", "/tmp/../etc/passwd", "-images.txt", "foo/../../etc/passwd"):
            with self.assertRaises(mirror.UsageError):
                mirror.safe_path(bad)

    def test_skopeo_login_passes_only_a_host_match(self):
        with mock.patch.object(mirror.subprocess, "run", return_value=mock.Mock(returncode=0)) as ran, \
                mock.patch("builtins.print"):
            mirror.skopeo_login("low.example.internal:5000", None, "robot", b"pw")
        args = ran.call_args.args[0]
        self.assertEqual(args[-1], "low.example.internal:5000")
        self.assertEqual(args[args.index("--username") + 1], "robot")
        self.assertNotIn("pw", args)
        for user in ("robot$project+ci", "DOMAIN\\user", "org+robot"):
            with mock.patch.object(mirror.subprocess, "run", return_value=mock.Mock(returncode=0)) as ran, \
                    mock.patch("builtins.print"):
                mirror.skopeo_login("low.example.internal", None, user, b"pw")
            args = ran.call_args.args[0]
            self.assertEqual(args[args.index("--username") + 1], user)
        with self.assertRaises(mirror.UsageError):
            mirror.skopeo_login("-host", None, "robot", b"pw")
        with self.assertRaises(mirror.UsageError):
            mirror.skopeo_login("low.example.internal", None, "-robot", b"pw")


if __name__ == "__main__":
    unittest.main()
