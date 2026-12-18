"""Expose the running loopback dashboard on one hotspot IPv4 address."""

import argparse
import ipaddress
import re
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4


class Gateway(BaseHTTPRequestHandler):
    def response_body(self, path, status, data):
        return data

    def origin(self):
        return "http://" + self.headers["Host"]

    def forward(self, port, path, headers, body=None):
        connection = HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            connection.request(self.command, path, body=body, headers=headers)
            response = connection.getresponse()
            data = self.response_body(path, response.status, response.read())
            self.send_response(response.status)
            self.send_header(
                "Content-Type", response.getheader("Content-Type", "application/json")
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except OSError:
            self.send_error(502)
        finally:
            connection.close()

    def allowed_host(self):
        addr, port = self.server.server_address
        return self.headers.get("Host") == f"{addr}:{port}"

    def do_GET(self):
        if not self.allowed_host():
            return self.send_error(403)
        if self.path in ("/", "/api/state", "/api/settings"):
            return self.forward(7580, self.path, {})
        if re.fullmatch(
            r"/history/Mobius/bean-farm/(telemetry|acknowledgements)(/[-\w]+|\?fu=1&ty=4&cra=\d{8}T\d{6}&crb=\d{8}T\d{6}&lim=1000)",
            self.path,
        ):
            return self.forward(
                7579,
                self.path[len("/history") :],
                {
                    "Accept": "application/json",
                    "X-M2M-Origin": "SOrigin",
                    "X-M2M-RI": uuid4().hex,
                },
            )
        self.send_error(404)

    def do_POST(self):
        if not self.allowed_host() or self.headers.get("Origin") != self.origin():
            return self.send_error(403)
        if self.path not in ("/api/settings", "/api/mode", "/api/commands", "/api/sensors"):
            return self.send_error(404)
        length = self.headers.get("Content-Length", "")
        if (
            self.headers.get("Content-Type") != "application/json"
            or not length.isdecimal()
            or not 0 < int(length) <= 1024
        ):
            return self.send_error(400)
        self.forward(
            7580,
            self.path,
            {"Content-Type": "application/json", "Origin": "http://127.0.0.1:7580"},
            self.rfile.read(int(length)),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("address", type=ipaddress.IPv4Address)
    address = parser.parse_args().address
    ThreadingHTTPServer((str(address), 7580), Gateway).serve_forever()
