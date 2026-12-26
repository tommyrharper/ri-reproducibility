"""python3 lifeos/test_server.py: the defaults.toml editor and the search flags, which need no Docker."""

import json
import socket
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import server

TOML = (Path(__file__).parent.parent / "defaults.toml").read_text()


class Server(unittest.TestCase):
    def test_set_entry_changes_one_entry_and_keeps_the_rest(self):
        new = server.set_entry(TOML, "parameter_space", "observation_minutes", {"min": 1.5, "max": 30.0, "enabled": False})
        space = {p["name"]: p for p in tomllib.loads(new)["parameter_space"]}
        self.assertEqual((space["observation_minutes"]["min"], space["observation_minutes"]["max"]), (1.5, 30.0))
        self.assertIs(space["observation_minutes"]["enabled"], False)
        old = {p["name"]: p for p in tomllib.loads(TOML)["parameter_space"]}
        self.assertEqual({k: v for k, v in space.items() if k != "observation_minutes"},
                         {k: v for k, v in old.items() if k != "observation_minutes"})  # fmt: skip
        self.assertEqual(new.count("#"), TOML.count("#"))
        bands = tomllib.loads(server.set_entry(TOML, "receiver_band", "P", {"enabled": True}))["receiver_band"]
        self.assertIs(next(b for b in bands if b["name"] == "P")["enabled"], True)
        with self.assertRaises(server.Refused):
            server.set_entry(TOML, "parameter_space", "nope", {"enabled": True})

    def test_a_log_range_is_edited_and_stays_above_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "defaults.toml"
            path.write_text('[[parameter_space]]\nname = "flux_ratio"\nmin = 1.0\nmax = 10.0\nkind = "log"\n')
            with mock.patch.object(server, "DEFAULTS", path):
                self.assertEqual(server.edit_param({"name": "flux_ratio", "max": 100})["space"][0]["max"], 100.0)
                with self.assertRaises(server.Refused):
                    server.edit_param({"name": "flux_ratio", "min": 0})

    def test_search_args(self):
        args = server.search_args({"imager": "r2d2", "then": "wsclean", "flags": {"nlive": "50", "max-ndead": "-1", "seed": ""},
                                   "synchronous": False, "tune": True, "enable": ["source_offset_fraction"], "disable": ["declination_deg"]})  # fmt: skip
        self.assertEqual(args, ["--then", "wsclean", "--nlive=50", "--max-ndead=-1", "--no-synchronous", "--tune",
                                "--enable-param", "source_offset_fraction", "--disable-param", "declination_deg"])  # fmt: skip
        for bad in ({"imager": "casa"}, {"imager": "r2d2", "flags": {"output-dir": "/etc"}},
                    {"imager": "r2d2", "flags": {"nlive": "5; rm -rf ~"}}, {"imager": "r2d2", "enable": ["../x"]}):  # fmt: skip
            with self.subTest(bad=bad), self.assertRaises(server.Refused):
                server.search_args(bad)

    def test_a_big_summary_is_read_from_its_ends(self):
        worst = {"eval_id": 7, "metrics": {"evaluations": 1}}
        whole = {"metric": "total_rms_jy", "polychord": {"nlive": 5}, "evaluations": [{"metric": "x" * 999}] * 300,
                 "worst_evaluation": worst, "total_wall_seconds": 1.5, "profiling": {}}  # fmt: skip
        want = {k: whole[k] for k in server.SUMMARY_FIELDS}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "summary.json"
            for indent in (None, 2):
                path.write_text(json.dumps(whole, indent=indent))
                with mock.patch.object(server, "read", side_effect=AssertionError("read whole")):
                    self.assertEqual(server.summary_ends(path), want)
            del whole["worst_evaluation"]  # an older run's
            path.write_text(json.dumps(whole))
            self.assertEqual(server.summary_ends(path), want | {"worst_evaluation": None})

    def test_body_size_is_limited(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        path = next(iter(server.POSTS))
        for length in (-1, server.MAX_BODY + 1):
            with self.subTest(length=length), socket.create_connection(httpd.server_address, timeout=3) as s:
                s.sendall(f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {length}\r\n\r\n".encode())
                self.assertIn(b" 413 ", s.recv(100))

    def test_an_unchanged_list_is_not_sent_again(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_port}/api/runs"
        cache = {"at": time.time(), "runs": [], "error": ""}
        with mock.patch.dict(server.runs_cache, cache), mock.patch.object(server, "launches", return_value=[]):
            with urllib.request.urlopen(url) as first:
                again = urllib.request.Request(url, headers={"If-None-Match": first.headers["ETag"]})
            server.runs_cache["at"] += 1  # read again, nothing new
            with self.assertRaises(urllib.error.HTTPError) as same:
                urllib.request.urlopen(again)
            same.exception.close()
            self.assertEqual(same.exception.code, 304)
            server.runs_cache["error"] = "changed"
            with urllib.request.urlopen(again) as changed:
                self.assertEqual(changed.status, 200)

    def test_csd3_reports_are_served_from_the_copy_and_nothing_beside_it(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "csd3-report"
        root.mkdir()
        (root / "index.html").write_text("all runs")
        (root.parent / "settings.json").write_text("{}")
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_port}/csd3-report/"
        with mock.patch.object(server, "CSD3_REPORT", root):
            with urllib.request.urlopen(base) as page:
                self.assertEqual(page.read(), b"all runs")
            with self.assertRaises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(base + "../settings.json")
            refused.exception.close()
            self.assertEqual(refused.exception.code, 404)

    def test_csd3_never_asks_the_owner_to_log_in(self):
        page = (Path(server.__file__).parent / "index.html").read_text().lower()
        for word in ("password", "one-time-code", "verification", "authenticator", "api/csd3/connect"):
            self.assertNotIn(word, page)
        self.assertNotIn("/api/csd3/connect", server.POSTS)

    def test_csd3_logs_itself_in_and_slows_down_when_refused(self):
        logins = []

        def run(args, **_):
            if args[0] == "ssh":  # -O check
                return mock.Mock(returncode=255)
            logins.append(args)
            return mock.Mock(returncode=code, stderr=error)

        with (tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, "MASTER", Path(tmp) / "master"),
              mock.patch.dict(server.login, {"after": 0.0, "wait": 60, "error": ""}), mock.patch("builtins.print"),
              mock.patch.object(server.subprocess, "run", run)):  # fmt: skip
            code, error = 0, ""
            self.assertEqual(server.master(), str(server.MASTER))
            self.assertEqual(logins[0][:3], ["ssh-mfa", "--exec", "csd3"])
            code = 255
            for error, wait in (("Connection timed out", 60), ("Permission denied", 120), ("Permission denied", 240)):
                self.assertIsNone(server.master())
                self.assertEqual(server.login["wait"], wait)
                tries = len(logins)
                self.assertIsNone(server.master())  # not before its time
                self.assertEqual(len(logins), tries)
                server.login["after"] = 0.0

    def test_check_again_waits_for_a_new_answer(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        with mock.patch.object(server, "csd3", return_value={}) as csd3:
            for query, fresh in (("?fresh", True), ("", False)):
                urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_port}/api/csd3{query}", timeout=3).close()
                csd3.assert_called_with(fresh)

    def test_csd3_is_asked_for_jobs_once_in_two_minutes(self):
        for age, calls in ((60, 0), (130, 1)):
            cache = {"at": 0, "asked": time.time() - age, "slurm": True, "jobs": [{"id": "1", "name": "a"}]}
            with (self.subTest(age=age), mock.patch.dict(server.csd3_cache, cache, clear=True), mock.patch.object(server, "master", return_value="sock"),
                  mock.patch.object(server, "ssh", return_value=mock.Mock(returncode=0, stdout="")) as ssh):  # fmt: skip
                server.csd3_lock.acquire()
                server.check_csd3()
                self.assertEqual(sum("squeue" in c.args[0] for c in ssh.call_args_list), calls)
                self.assertEqual(len(server.csd3_cache["jobs"]), 1 - calls)

    def test_csd3_says_when_its_answer_is_old(self):
        for age, stale in ((30, False), (3600, True)):
            with (self.subTest(age=age), mock.patch.dict(server.csd3_cache, {"at": time.time() - age, "jobs": []}, clear=True),
                  mock.patch.object(server.threading, "Thread") as check):  # fmt: skip
                self.assertEqual(server.csd3()["stale"], stale)
                check.assert_called_once()
                server.csd3_lock.release()  # the check that never ran

    def test_csd3_report_refuses_a_name_that_is_not_a_run(self):
        for bad in ("../x", "a b", "x;id", "x\n;id", ""):
            with self.subTest(bad=bad), self.assertRaises(server.Refused):
                server.csd3_report({"name": bad})

    def test_a_report_is_not_built_twice(self):
        cases = (({"jobs": [{"name": "report-a"}]}, "", "building"), ({}, "python3 generate_report.py --run x/a", "building"),
                 ({"built": ["a.html"]}, "", "copying"))  # fmt: skip
        for cache, here, state in cases:
            with (self.subTest(state=state, here=here), mock.patch.dict(server.csd3_cache, cache),
                  mock.patch.object(server, "reports_building_here", return_value=here),
                  mock.patch.object(server, "submit_report") as submit):  # fmt: skip
                with self.assertRaisesRegex(server.Refused, f"already {state}"):
                    server.csd3_report({"name": "a"})
                submit.assert_not_called()
                server.csd3_report({"name": "b"})
                submit.assert_called_once_with("b")

    def test_compare(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "a").mkdir()
        made = root / "gallery"
        made.mkdir()
        server.write(root / "runs.json", {"runs": [{"name": "far"}]})

        def plot(*args, timeout):
            self.assertEqual(args, ("plot", "likelihood", str(root / "a"), str(root / "chains" / "far")))
            for suffix in ("", "-side-by-side"):
                (made / f"far-vs-a{suffix}.png").touch()
            return subprocess.CompletedProcess(args, 0, f"wrote {made}/far-vs-a.png\nwrote {made}/far-vs-a-side-by-side.png\n", "")

        with (mock.patch.multiple(server, RESULTS=root, CSD3_RUNS=root / "runs.json", CSD3_CHAINS=root / "chains", COMPARISONS=made),
              mock.patch.object(server, "master", return_value=None) as master, mock.patch.object(server, "ri", side_effect=plot) as ri,
              mock.patch.object(server, "copy_chains") as copy):  # fmt: skip
            for bad in (None, ["a"], ["a", "a"], ["a", "../a"], ["a", "gone"], ["a", 1]):
                with self.subTest(bad=bad), self.assertRaises(server.Refused):
                    server.compare({"runs": bad})
            with self.assertRaisesRegex(server.Refused, "not connected"):
                server.compare({"runs": ["a", "far"]})
            master.return_value = "sock"
            with server.compare_lock, self.assertRaisesRegex(server.Refused, "still being drawn"):
                server.compare({"runs": ["a", "far"]})
            ri.assert_not_called()
            server.compare({"runs": ["a", "far"]})
            with server.compare_lock:  # drawn
                pass
            copy.assert_called_once_with("far", "sock")
            now = server.comparisons()
            self.assertEqual((now["job"]["made"], now["job"]["error"], now["job"]["running"]), ("far-vs-a", "", False))
            self.assertEqual([(c["name"], c["runs"]) for c in now["comparisons"]], [("far-vs-a", ["far", "a"])])
            ri.side_effect = lambda *a, timeout: subprocess.CompletedProcess(a, 1, "", "Traceback\nno chains")
            server.compare({"runs": ["a", "far"]})
            with server.compare_lock:
                pass
            self.assertEqual(server.comparisons()["job"]["error"], "no chains")


if __name__ == "__main__":
    unittest.main()
