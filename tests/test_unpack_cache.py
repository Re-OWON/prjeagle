"""unpack_fast decode-cache location: under the user cache directory, never in the chip database directory."""
import os
import tempfile
import unittest
from unittest import mock

from prjeagle import unpack_fast


def env(**kw):
    """Environment with the cache variables replaced by kw (None = unset)."""
    e = {k: v for k, v in os.environ.items() if k not in ("XDG_CACHE_HOME", unpack_fast.CACHE_ENV)}
    e.update({k: v for k, v in kw.items() if v is not None})
    return mock.patch.dict(os.environ, e, clear=True)


class CachePath(unittest.TestCase):
    def test_default_is_xdg_cache_home(self):
        with env(XDG_CACHE_HOME="/xdg"):
            self.assertEqual(unpack_fast.cache_dir(), "/xdg/prjeagle")

    def test_default_without_xdg_is_home_cache(self):
        with env(HOME="/home/someone"):
            self.assertEqual(unpack_fast.cache_dir(), "/home/someone/.cache/prjeagle")

    def test_relative_xdg_is_ignored(self):
        with env(XDG_CACHE_HOME="rel", HOME="/home/someone"):
            self.assertEqual(unpack_fast.cache_dir(), "/home/someone/.cache/prjeagle")

    def test_env_override_beats_xdg_and_argument_beats_env(self):
        with env(XDG_CACHE_HOME="/xdg", EG4_UNPACK_CACHE_DIR="/from-env"):
            self.assertEqual(unpack_fast.cache_dir(), "/from-env")
            self.assertEqual(unpack_fast.cache_dir("/explicit"), "/explicit")

    def test_file_is_outside_the_db_dir_and_one_per_db(self):
        with tempfile.TemporaryDirectory(prefix="prjeagle-test-") as d, env(XDG_CACHE_HOME=d + "/cache"):
            a, b = os.path.join(d, "dbA"), os.path.join(d, "dbB")
            os.makedirs(a)
            os.makedirs(b)
            pa, pb = unpack_fast.cache_path(a), unpack_fast.cache_path(b)
            self.assertNotEqual(pa, pb)
            self.assertEqual(os.path.dirname(pa), d + "/cache/prjeagle")
            for p in (pa, pb):
                self.assertTrue(os.path.basename(p).startswith("eg4_unpack_") and p.endswith(".pkl"))
                self.assertFalse(p.startswith(a) or p.startswith(b))
            self.assertEqual(os.listdir(a) + os.listdir(b), [])           # nothing written to the db dirs

    def test_cache_dir_option_is_accepted(self):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            unpack_fast.main(["--help"])
        self.assertIn("--cache-dir", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
