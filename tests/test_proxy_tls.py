"""在回环端口实测代理 TLS 探针, 只使用临时 CA 和测试证书."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ai_stack"))
if sys.platform.startswith("linux"):
    import proxy_release as release


HOST = "proxy.test"


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux")
class ProxyEndpointTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.configs = {"sing-box": root / "config.json", "caddy": root / "Caddyfile"}
        self.enterContext(patch.object(release, "CONFIGS", self.configs))
        self.command = self.enterContext(patch.object(release, "command"))
        self.check = self.enterContext(patch.object(release, "check_tls"))

    def test_anytls_uses_each_enabled_tls_port_and_server_name(self):
        records = [
            {"type": "anytls", "tag": "second", "listen": "::", "listen_port": 18444,
             "tls": {"enabled": True, "server_name": "second.test"}},
            {"type": "anytls", "tag": "first", "listen": "0.0.0.0", "listen_port": 18443,
             "tls": {"enabled": True, "server_name": "first.test"}},
        ]
        self.configs["sing-box"].write_text(json.dumps({"inbounds": records}))
        self.assertEqual(release.endpoints("sing-box"), [
            ("0.0.0.0", 18443, "first.test"), ("::", 18444, "second.test"),
        ])

    def test_anytls_rejects_empty_or_missing_tls_configuration(self):
        base = {"type": "anytls", "listen": "::", "listen_port": 18443, "tag": "test"}
        invalid = [
            {}, {"inbounds": []}, {"inbounds": [base]},
            {"inbounds": [dict(base, tls={"enabled": False, "server_name": HOST})]},
            {"inbounds": [dict(base, tls={"enabled": True})]},
            {"inbounds": [dict(base, tls={"enabled": True, "server_name": ""})]},
        ]
        for data in invalid:
            with self.subTest(data=data), self.assertRaises(release.PackageError):
                self.configs["sing-box"].write_text(json.dumps(data))
                release.endpoints("sing-box")

    def test_caddy_checks_nested_hosts_and_ignores_cleartext_server(self):
        self.configs["caddy"].write_text("a.test, b.test, c.test {\n respond ok\n}\n")
        nested = {"match": [{"host": ["c.test"]}],
                  "handle": [{"handler": "static_response", "body": "ok"}]}
        secure = {"listen": [":443"], "routes": [
            {"match": [{"host": ["b.test", "a.test"]}]},
            {"handle": [{"handler": "subroute", "routes": [nested]}]},
        ]}
        plain = {"listen": [":80"], "routes": [{"match": [{"host": ["plain.test"]}]}]}
        servers = {"srv0": secure, "srv1": plain}
        self.command.return_value = json.dumps({"apps": {"http": {"servers": servers}}}).encode()
        self.assertEqual(release.endpoints("caddy"), [
            ("*", 443, "a.test"), ("*", 443, "b.test"), ("*", 443, "c.test"),
        ])

    def test_caddy_rejects_absent_https_routes(self):
        self.configs["caddy"].write_text(":80 {\n respond ok\n}\n")
        for raw in (b"{}", b'{"apps":{"http":{"servers":{}}}}'):
            self.command.return_value = raw
            with self.subTest(raw=raw), self.assertRaises(release.PackageError):
                release.endpoints("caddy")

    def test_probe_rejects_missing_wrong_address_or_shared_listener(self):
        owner = b'("sing-box",pid=123,fd=6)'
        other = b'("sing-box",pid=1234,fd=9)'
        row = b'LISTEN 0 4096 0.0.0.0:18443 0.0.0.0:* users:(%s)\n'
        invalid = [
            b"", b"LISTEN 0", (row % owner).replace(b":18443", b":invalid"),
            (row % owner).replace(b"0.0.0.0:18443", b"192.0.2.4:18443"),
            row % other, row % (owner + b"," + other),
        ]
        for raw in invalid:
            self.command.return_value = raw
            with self.subTest(raw=raw), self.assertRaises(release.PackageError):
                release.probe("sing-box", 123, [("0.0.0.0", 18443, HOST)])
        self.check.assert_not_called()

    def test_probe_checks_each_sni_on_shared_caddy_port(self):
        self.command.return_value = b'LISTEN 0 4096 *:443 *:* users:(("caddy",pid=123,fd=6))\n'
        targets = [("*", 443, "a.test"), ("*", 443, "b.test")]
        release.probe("caddy", 123, targets)
        calls = self.check.call_args_list
        self.assertEqual([c.args[2:] for c in calls], [(443, "a.test"), (443, "b.test")])
        for call in calls:
            self.assertIn(call.args[1], ("127.0.0.1", "::1"))

    def test_probe_redacts_domain_on_tls_error(self):
        self.command.return_value = b'LISTEN 0 4096 *:443 *:* users:(("caddy",pid=123,fd=6))\n'
        self.check.side_effect = [None, ssl.SSLError("bad certificate for private.test")]
        with self.assertRaises(release.PackageError) as error:
            release.probe("caddy", 123, [("*", 443, "a.test"), ("*", 443, "private.test")])
        self.assertEqual(self.check.call_count, 2)
        self.assertNotIn("private.test", str(error.exception))


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux 和 OpenSSL 3")
class ProxyTLSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))

        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=root, check=True, timeout=15,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

        key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-noenc")
        openssl("req", "-x509", *key, "-keyout", "ca.key", "-out", "ca.pem",
                "-subj", "/CN=Temporary CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        openssl("req", "-new", *key, "-keyout", "server.key", "-out", "server.csr",
                "-subj", f"/CN={HOST}")
        (root / "index").touch()
        (root / "serial").write_text("01\n")
        (root / "ca.cnf").write_text(f"""[ca]
default_ca = test
[test]
database = index
serial = serial
new_certs_dir = .
certificate = ca.pem
private_key = ca.key
default_md = sha256
default_days = 1
unique_subject = no
policy = policy
x509_extensions = server
[policy]
commonName = supplied
[server]
basicConstraints = critical,CA:FALSE
subjectAltName = DNS:{HOST}
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
""")
        issue = ("ca", "-config", "ca.cnf", "-batch", "-notext", "-in", "server.csr")
        openssl(*issue, "-out", "valid.pem")
        openssl(*issue, "-out", "expired.pem", "-startdate", "20000101000000Z",
                "-enddate", "20010101000000Z")

    def setUp(self):
        self.client = ssl.create_default_context(cafile=str(self.root / "ca.pem"))
        self.listener = self.enterContext(socket.socket())
        self.listener.bind(("127.0.0.1", 0))
        self.listener.settimeout(5)
        self.address, self.port = self.listener.getsockname()

    def probe(self, host=HOST, cert="valid.pem", *, reject=False):
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(self.root / cert, self.root / "server.key")
        names = []
        server.set_servername_callback(lambda sock, name, ctx: names.append(name))
        self.listener.listen()

        def serve():
            conn, _ = self.listener.accept()
            with conn:
                conn.settimeout(5)
                try:
                    with server.wrap_socket(conn, server_side=True):
                        pass
                except (ssl.SSLError, ConnectionResetError):
                    if not reject:
                        raise

        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(serve)
            if reject:
                with self.assertRaises(ssl.SSLError):
                    release.check_tls(self.client, self.address, self.port, host)
            else:
                release.check_tls(self.client, self.address, self.port, host)
            task.result()
        self.assertEqual(names, [host])

    def test_verified_handshake_sends_sni(self):
        self.probe()

    def test_different_hostname_on_same_port_is_rejected(self):
        self.probe()
        self.probe("other.test", reject=True)

    def test_expired_certificate_is_rejected(self):
        self.probe(cert="expired.pem", reject=True)

    def test_untrusted_ca_is_rejected(self):
        self.client = ssl.create_default_context()
        self.probe(reject=True)

    def test_bound_port_without_listener_is_rejected(self):
        with self.assertRaises(OSError):
            release.check_tls(self.client, self.address, self.port, HOST)
