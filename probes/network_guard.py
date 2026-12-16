"""Constrain Python network use before loading third-party probe code."""

import ipaddress
import socket
import sys


def restrict_network(allowed_port=None, *, allow_loopback=False):
    def check_host(host, port):
        try:
            allowed = ipaddress.ip_address(host).is_loopback and (allow_loopback or int(port) == allowed_port)
        except (TypeError, ValueError):
            allowed = False
        if not allowed:
            raise PermissionError("probe network policy rejected a non-allowed endpoint")

    def audit(event, args):
        if event in {"socket.connect", "socket.sendto"}:
            sock, address = args
            if sock.family in {socket.AF_INET, socket.AF_INET6}:
                check_host(address[0], address[1])
            else:
                raise PermissionError("probe network policy rejected a non-IP socket")
        elif event == "socket.getaddrinfo":
            check_host(args[0], args[1])
        elif event in {"socket.gethostbyname", "socket.gethostbyaddr", "socket.getnameinfo"}:
            raise PermissionError("probe network policy rejected a resolver request")

    sys.addaudithook(audit)
