"""Connection to the operator's dedicated, authorized XtQuant quote gateway."""
from ipaddress import IPv4Address, IPv4Network
import os


PRIVATE_GATEWAYS = tuple(map(IPv4Network, (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
)))


class XtGatewayError(RuntimeError):
    """Safe operational error whose message contains only a reason code."""


def connect_xtdata(*, host=None, port=None):
    """Bind the SDK and any SDK reconnects to one explicitly configured endpoint."""
    host = host if host is not None else os.environ.get("ATI_XTQUANT_HOST")
    port = port if port is not None else os.environ.get("ATI_XTQUANT_PORT")
    if not host or not port:
        raise XtGatewayError("XT_GATEWAY_NOT_CONFIGURED")
    try:
        address = IPv4Address(host)
        number = int(port)
        allowed = address.is_loopback or any(address in network for network in PRIVATE_GATEWAYS)
        if not allowed or not 1 <= number <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        raise XtGatewayError("XT_GATEWAY_CONFIG_INVALID") from None
    try:
        from xtquant import xtdata
    except (ImportError, OSError):
        raise XtGatewayError("XT_SDK_UNAVAILABLE") from None
    try:
        xtdata.enable_hello = False
        # With remember_if_success=False, SDK get_client() falls back to local discovery after a disconnect.
        connection = xtdata.reconnect(ip=str(address), port=number, remember_if_success=True)
        if not connection or not connection.is_connected():
            raise XtGatewayError("XT_GATEWAY_CONNECTION_FAILED")
    except Exception:
        raise XtGatewayError("XT_GATEWAY_CONNECTION_FAILED") from None
    return xtdata
