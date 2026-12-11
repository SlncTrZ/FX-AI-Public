import ipaddress
import socket


def primary_ipv4():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Ask the routing table; UDP connect sends no payload.
            sock.connect(('192.0.2.1', 9))
            ip = ipaddress.IPv4Address(sock.getsockname()[0])
            if not ip.is_loopback and not ip.is_unspecified:
                return str(ip)
    except (OSError, ValueError):
        pass
    return '127.0.0.1'
