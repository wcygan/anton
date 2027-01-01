"""LAN DNS checks, using only synthetic names and a loopback DNS server."""

import contextlib
import importlib.util
import io
import shutil
import socket
import struct
import subprocess
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "dns-smoke.py"
spec = importlib.util.spec_from_file_location("dns_smoke", SCRIPT)
dns = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dns)

NAME = "envoy-internal.network.example.invalid."
EXPECTED = "192.0.2.3"
ANSWER = f""";; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 42
;; flags: qr aa rd; QUERY: 1, ANSWER: 1, AUTHORITY: 0, ADDITIONAL: 0
;; ANSWER SECTION:
{NAME} 1 IN A {EXPECTED}
"""


class DnsSmokeTests(unittest.TestCase):
    def test_one_absolute_service_name_from_the_configured_zone(self):
        self.assertEqual(dns.service_name(".:1053 {\n    k8s_gateway example.invalid. {\n"), NAME)
        for zone in ("", ".", "x..test", "-x.test", "x.test +tcp", "x.test {\nk8s_gateway y.test"):
            with self.subTest(zone=zone), self.assertRaises(ValueError):
                dns.service_name(f"k8s_gateway {zone} {{")

    def test_fail_closed_before_queries_when_load_balancer_drifted(self):
        with (
            patch.object(dns, "intended_ip", side_effect=["192.0.2.2", EXPECTED]),
            patch.object(dns, "kube_get", return_value={
                "spec": {"type": "LoadBalancer"}, "status": {"loadBalancer": {"ingress": [{"ip": EXPECTED}]}},
            }),
            patch.object(dns, "query") as query,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(dns.main(), 1)
            query.assert_not_called()

    def test_rejects_truncation_wrong_owner_empty_and_ambiguous_answers(self):
        self.assertIsNone(dns.check_answer(ANSWER, NAME, EXPECTED))
        for response in (
            ANSWER.replace("qr", "qr tc"), ANSWER.replace("NOERROR", "NXDOMAIN"),
            ANSWER.replace(NAME, "other.invalid."), ANSWER.replace(EXPECTED, "192.0.2.4"),
            ANSWER.split(NAME)[0], ANSWER + f"{NAME} 1 IN A 192.0.2.4\n",
        ):
            with self.subTest(response=response):
                self.assertIsNotNone(dns.check_answer(response, NAME, EXPECTED))

    def test_transport_failure_does_not_skip_other_query_or_leak_zone(self):
        with (
            patch.object(dns, "targets", return_value=("192.0.2.2", NAME, EXPECTED)),
            patch.object(subprocess, "run", side_effect=[
                subprocess.TimeoutExpired(["dig", NAME], 3), subprocess.CompletedProcess([], 0, ANSWER)
            ]) as dig,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(dns.main(), 1)
        udp, tcp = dig.call_args_list
        self.assertIn("+notcp", udp.args[0])
        self.assertIn("+ignore", udp.args[0])
        self.assertIn("+tcp", tcp.args[0])
        for call in (udp, tcp):
            self.assertIn("@192.0.2.2", call.args[0])
            self.assertIn("+tries=1", call.args[0])
            self.assertNotIn(NAME, call.args[0])
            self.assertEqual(call.kwargs["input"], NAME + " A\n")
        self.assertIn("FAIL  UDP", output.getvalue())
        self.assertIn("PASS  TCP", output.getvalue())
        self.assertNotIn(NAME, output.getvalue())

    @unittest.skipUnless(shutil.which("dig"), "dig is an operator prerequisite")
    def test_real_dig_uses_the_selected_transport(self):
        # Some dig versions ignore transport options in batch input. Serve
        # only the requested transport on an ephemeral loopback port.
        run = subprocess.run
        for protocol in ("UDP", "TCP"):
            tcp = protocol == "TCP"
            with (self.subTest(protocol=protocol),
                  socket.socket(socket.AF_INET, socket.SOCK_STREAM if tcp else socket.SOCK_DGRAM) as server,
                  ThreadPoolExecutor(max_workers=1) as pool):
                server.bind(("127.0.0.1", 0))
                server.settimeout(4)
                if tcp:
                    server.listen()

                def local_dig(argv, **kwargs):
                    argv[argv.index("-p") + 1] = str(server.getsockname()[1])
                    return run(argv, **kwargs)

                with patch.object(subprocess, "run", side_effect=local_dig):
                    client = pool.submit(dns.query, "127.0.0.1", NAME, EXPECTED, protocol)
                    if tcp:
                        with server.accept()[0] as connection:
                            connection.settimeout(3)
                            with connection.makefile("rb") as stream:
                                question = stream.read(int.from_bytes(stream.read(2), "big"))
                            response = dns_response(question)
                            connection.sendall(struct.pack("!H", len(response)) + response)
                    else:
                        question, peer = server.recvfrom(1024)
                        server.sendto(dns_response(question), peer)
                    self.assertIsNone(client.result())


def dns_response(question):
    # Echo the ID and question, then one compressed A record with a 1s TTL.
    header = question[:2] + struct.pack("!5H", 0x8580, 1, 1, 0, 0)
    answer = struct.pack("!HHHIH", 0xC00C, 1, 1, 1, 4) + socket.inet_aton(EXPECTED)
    return header + question[12:] + answer
