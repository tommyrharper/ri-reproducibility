"""python3 lifeos/test_server.py: the defaults.toml editor and the search flags, which need no Docker."""

import socket
import threading
import tomllib
import unittest
from pathlib import Path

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

    def test_search_args(self):
        args = server.search_args({"imager": "r2d2", "then": "wsclean", "flags": {"nlive": "50", "max-ndead": "-1", "seed": ""},
                                   "synchronous": False, "enable": ["source_offset_fraction"], "disable": ["declination_deg"]})  # fmt: skip
        self.assertEqual(args, ["--then", "wsclean", "--nlive=50", "--max-ndead=-1", "--no-synchronous",
                                "--enable-param", "source_offset_fraction", "--disable-param", "declination_deg"])  # fmt: skip
        for bad in ({"imager": "casa"}, {"imager": "r2d2", "flags": {"output-dir": "/etc"}},
                    {"imager": "r2d2", "flags": {"nlive": "5; rm -rf ~"}}, {"imager": "r2d2", "enable": ["../x"]}):  # fmt: skip
            with self.subTest(bad=bad), self.assertRaises(server.Refused):
                server.search_args(bad)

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


if __name__ == "__main__":
    unittest.main()
