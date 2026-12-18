"""Share the dashboard and advertise the Wi-Fi address via mDNS and UDP."""

import argparse
from contextlib import ExitStack
import ipaddress
import re
import socket
import threading
import time
from http.server import ThreadingHTTPServer

import ifaddr
from zeroconf import Error as ZeroconfError, ServiceInfo, Zeroconf
from hotspot import Gateway

HOST = "bean-farm.local"
DISCOVERY_PORT = 37579
DISCOVER = re.compile(rb"BEAN-FARM/1 DISCOVER ([0-9a-f]{32})")


class LanGateway(Gateway):
    def allowed_host(self):
        return super().allowed_host() or self.headers.get("Host", "").lower() == HOST + ":7580"


def wifi_interface(index):
    for adapter in ifaddr.get_adapters():
        if adapter.index == index:
            for item in adapter.ips:
                if item.is_IPv4 and not ipaddress.ip_address(item.ip).is_link_local:
                    return ipaddress.IPv4Interface((item.ip, item.network_prefix))
    return None


# P07 · Wi-Fi 주소가 바뀔 수 있으므로 요청마다 송신자가 같은 대역인지 확인한다.
def discovery_reply(packet, peer_ip, index):
    match = DISCOVER.fullmatch(packet)
    if not match:
        return None
    interface = wifi_interface(index)
    if not interface:
        return None
    peer = ipaddress.IPv4Address(peer_ip)
    if peer not in interface.network or peer in (
        interface.network.network_address,
        interface.network.broadcast_address,
    ):
        return None
    nonce = match[1].decode("ascii")
    return f"BEAN-FARM/1 HERE {nonce} {interface.ip} 7579".encode("ascii")


def serve_discovery(index):
    # Receive broadcasts on the wildcard socket. Validate the current Wi-Fi subnet
    # for each valid request so a lease change cannot leave a stale advertised IP.
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind(("", DISCOVERY_PORT))
                print(f"UDP discovery listening on {DISCOVERY_PORT}", flush=True)
                while True:
                    try:
                        packet, peer = sock.recvfrom(65535)
                    except ConnectionResetError:
                        continue
                    reply = discovery_reply(packet, peer[0], index)
                    if reply:
                        sock.sendto(reply, peer)
                        print(f"UDP discovery reply to {peer[0]}", flush=True)
        except OSError as exc:
            print(f"UDP discovery: {exc}", flush=True)
            time.sleep(3)


def serve_online(index):
    try:
        from registry_publish import run_registry

        run_registry(lambda: wifi_interface(index))
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Online address unavailable: {type(exc).__name__}", flush=True)


def serve_browser_address(index):
    # Keep the Pi's own retries and discovery independent of browser publishing.
    try:
        from dashboard_link import run

        run(lambda: wifi_interface(index))
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Dashboard address unavailable: {type(exc).__name__}", flush=True)


def serve_root_link(index):
    try:
        from root_link import run

        run(lambda: wifi_interface(index))
    except (ImportError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Dashboard root unavailable: {type(exc).__name__}", flush=True)


def advertise(stack, ip):
    dns = Zeroconf(interfaces=[ip])
    stack.callback(dns.close)
    for service, port in [("_http._tcp.local.", 7580), ("_mobius._tcp.local.", 7579)]:
        info = ServiceInfo(
            service,
            "Bean Farm." + service,
            server=HOST + ".",
            addresses=[socket.inet_aton(ip)],
            port=port,
        )
        dns.register_service(info)
        stack.callback(dns.unregister_service, info)


def share(ip, index):
    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer((ip, 7580), LanGateway))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        stack.callback(server.shutdown)
        try:
            advertise(stack, ip)
            print(f"{HOST} -> {ip}", flush=True)
        except (OSError, ZeroconfError) as exc:
            print(f"mDNS: {exc}", flush=True)
        while True:
            time.sleep(3)
            current = wifi_interface(index)
            if not current or str(current.ip) != ip:
                return


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("interface_index", type=int)
    index = parser.parse_args().interface_index
    threading.Thread(target=serve_discovery, args=(index,), daemon=True).start()
    threading.Thread(target=serve_online, args=(index,), daemon=True).start()
    threading.Thread(target=serve_browser_address, args=(index,), daemon=True).start()
    threading.Thread(target=serve_root_link, args=(index,), daemon=True).start()
    while True:
        try:
            interface = wifi_interface(index)
            if interface:
                share(str(interface.ip), index)
        except (OSError, ZeroconfError) as exc:
            print(exc, flush=True)
        time.sleep(3)
