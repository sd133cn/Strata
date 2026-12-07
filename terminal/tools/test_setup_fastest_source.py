"""--source fastest (START-HERE.bat's default): huggingface.co, hf-mirror.com and ModelScope are timed once, and the
fastest that answers serves every file.  No network: three local HTTP servers stand in for the hosts, and the pin still
decides which bytes are accepted (a wrong file from any host is deleted).

    python -m unittest tools.test_setup_fastest_source
"""
from __future__ import annotations

import hashlib
import http.server
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import setup  # noqa: E402

REPO = "ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF"
PATH = "Q2_0/Qwen3.8-Flash-Next-GSQ-RCO-Q2_0-00002-of-00002.gguf"
DATA = os.urandom(400_000)


class Site:
    """One host: a folder of files, a slowdown (seconds per 64 KiB sent) and the paths it was asked for."""

    def __init__(self, delay: float = 0.0):
        self.root = Path(tempfile.mkdtemp())
        self.delay, self.paths = delay, []
        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def copyfile(self, source, output):
                while True:
                    b = source.read(64 << 10)
                    if not b:
                        return
                    output.write(b)
                    if outer.delay:
                        time.sleep(outer.delay)

            def send_head(self):
                outer.paths.append(self.path)
                return super().send_head()

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **k: Handler(*a, directory=str(self.root), **k))
        self.httpd.daemon_threads = True
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def file(self, rel: str, data: bytes = DATA):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return self

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        for name in ("say", "ok", "warn"):
            p = mock.patch.object(setup, name, lambda *a, **k: None)
            p.start()
            self.addCleanup(p.stop)
        for d in (setup._host_speed, setup._chosen, setup._sources, setup._ms_files):
            d.clear()
            self.addCleanup(d.clear)
        env = mock.patch.dict(os.environ, {"STRATA_SOURCE": "fastest"}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dst = Path(self.tmp.name) / "out" / Path(PATH).name
        self.files = []

    def tearDown(self):
        for s in self.files:
            s.close()

    def three_hosts(self, hf_delay=0.0, mirror_delay=0.0, ms_delay=0.0):
        """A local Hugging Face, hf-mirror and ModelScope, each with the file; returns the huggingface URL."""
        self.hf, self.mirror, self.ms = Site(hf_delay), Site(mirror_delay), Site(ms_delay)
        self.files += [self.hf, self.mirror, self.ms]
        for s in (self.hf, self.mirror):
            s.file(REPO + "/resolve/main/" + PATH)
        self.ms.file("models/" + REPO + "/resolve/master/" + PATH)
        os.environ["HF_ENDPOINT"] = self.hf.base
        os.environ["MODELSCOPE_ENDPOINT"] = self.ms.base
        p = mock.patch.object(setup, "HF_MIRROR", self.mirror.base)   # the mirror is a constant in setup.py
        p.start()
        self.addCleanup(p.stop)
        return self.hf.base + "/" + REPO + "/resolve/main/" + PATH


class Probes(Base):
    def test_the_three_hosts_and_the_fastest(self):
        url = self.three_hosts(hf_delay=0.002, mirror_delay=0.0, ms_delay=0.002)
        urls = setup.probe_urls(url)
        self.assertEqual(urls["huggingface"], url)
        self.assertEqual(urls["hf-mirror"], self.mirror.base + "/" + REPO + "/resolve/main/" + PATH)
        self.assertEqual(urls["modelscope"], self.ms.base + "/models/" + REPO + "/resolve/master/" + PATH)
        speed = setup.fastest_host(url)
        self.assertGreater(setup._host_speed["hf-mirror"], 0)
        self.assertGreater(setup._host_speed["hf-mirror"], setup._host_speed["huggingface"])
        self.assertEqual(speed, "hf-mirror")
        self.assertTrue(self.mirror.paths)

    def test_a_tie_goes_to_huggingface(self):
        url = self.three_hosts()
        for label in ("huggingface", "hf-mirror", "modelscope"):
            setup._host_speed[label] = 5e6
        self.assertEqual(setup.fastest_host(url), "huggingface")

    def test_a_host_that_does_not_answer_scores_zero(self):
        url = self.three_hosts()
        with mock.patch.object(setup, "_urlopen", side_effect=OSError("no route")):
            setup.fastest_host(url)
        self.assertEqual(setup._host_speed, {"huggingface": 0.0, "hf-mirror": 0.0, "modelscope": 0.0})

    def test_the_probe_runs_once_per_run(self):
        url = self.three_hosts()
        setup.fastest_host(url)
        before = (len(self.hf.paths), len(self.mirror.paths), len(self.ms.paths))
        setup.fastest_host(url)
        setup.fastest_host(url)
        self.assertEqual((len(self.hf.paths), len(self.mirror.paths), len(self.ms.paths)), before)

    def test_a_mirror_that_is_huggingface_is_not_probed_twice(self):
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"
        with mock.patch.object(setup, "HF_MIRROR", "https://hf-mirror.com"):
            self.assertNotIn("hf-mirror", setup.probe_urls("https://hf-mirror.com/" + REPO + "/resolve/main/" + PATH))

    def test_a_url_outside_the_known_repositories_is_one_host(self):
        url = "https://github.com/example/repo/archive/main.zip"
        self.assertEqual(setup.probe_urls(url), {"huggingface": url})


class Download(Base):
    def pin(self, sha):
        return mock.patch.object(setup, "REPO_PINS", {**setup.REPO_PINS, REPO: {Path(PATH).name: (len(DATA), sha)}})

    def fastest(self, url, label="hf-mirror"):
        """The speeds the probe would have measured: the named host fastest, so the test does not depend on timing."""
        setup._host_speed.update({"huggingface": 1e6, "hf-mirror": 1e6, "modelscope": 1e6})
        setup._host_speed[label] = 9e6
        self.assertEqual(setup.fastest_host(url), label)
        self.hf.paths.clear()                                     # what follows is the download alone
        self.mirror.paths.clear()
        self.ms.paths.clear()

    def test_the_download_goes_to_the_fastest_and_is_checked(self):
        url = self.three_hosts()
        self.fastest(url)
        sha = hashlib.sha256(DATA).hexdigest()
        with self.pin(sha):
            setup.download(url, self.dst)
        self.assertEqual(self.dst.read_bytes(), DATA)
        self.assertIn("sha256 " + sha, self.dst.with_name(self.dst.name + ".done").read_text())
        self.assertTrue(any(PATH in p for p in self.mirror.paths))
        self.assertFalse(any(PATH in p for p in self.hf.paths))     # the slow host was not asked for the file

    def test_the_pin_decides_over_whichever_host_served_it(self):
        """A file the fastest host has but whose bytes are not the pinned ones is deleted, as from Hugging Face."""
        url = self.three_hosts()
        self.fastest(url)
        self.mirror.file(REPO + "/resolve/main/" + PATH, b"\0" * len(DATA))
        with self.pin("0" * 64), mock.patch.object(setup, "say"), mock.patch.object(setup, "warn"), self.assertRaises(SystemExit):
            setup.download(url, self.dst)
        self.assertFalse(self.dst.exists())

    def test_a_file_the_fastest_host_lacks_comes_from_huggingface(self):
        """A repository the mirror has not taken yet: one 404, then the same file from huggingface.co."""
        url = self.three_hosts()
        self.fastest(url)
        (self.mirror.root / REPO / "resolve" / "main" / PATH).unlink()     # the mirror does not have it
        with self.pin(hashlib.sha256(DATA).hexdigest()):
            setup.download(url, self.dst)
        self.assertEqual(self.dst.read_bytes(), DATA)
        self.assertTrue(any(PATH in p for p in self.hf.paths))

    def test_huggingface_is_the_choice_when_no_host_answered(self):
        url = self.three_hosts()
        with mock.patch.object(setup, "_urlopen", side_effect=OSError("no route")):
            self.assertEqual(setup.fastest_url(url), (url, None))

    def test_the_helper_tools_get_the_chosen_host(self):
        """tools/mtp_fetch.py reads STRATA_SOURCE itself: setup passes the host the probe chose, not "fastest"."""
        url = self.three_hosts()
        for label, want in (("hf-mirror", {"STRATA_SOURCE": "huggingface", "HF_ENDPOINT": self.mirror.base}),
                            ("modelscope", {"STRATA_SOURCE": "modelscope"}),
                            ("huggingface", {"STRATA_SOURCE": "huggingface"})):
            self.fastest(url, label)
            setup._chosen[:] = [label]
            self.assertEqual(setup.tools_source_env(), want, label)

    def test_the_other_sources_do_not_probe(self):
        url = self.three_hosts()
        for want in ("huggingface", "auto", "modelscope"):
            os.environ["STRATA_SOURCE"] = want
            setup._sources.clear()
            with mock.patch.object(setup, "probe_speeds", side_effect=AssertionError("not with " + want)):
                self.assertEqual(setup.model_source(), "modelscope" if want == "modelscope" else "huggingface")
        self.assertEqual(setup.source_choice(), "modelscope")


if __name__ == "__main__":
    unittest.main()
