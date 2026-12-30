"""Strict operator-supplied configuration; no host identities are defaults."""

import ipaddress
import re
import uuid

from .deployment import DeploymentError
from .native_rgb600 import OPT_IN

RUNTIME_KEYS = frozenset(
    (
        "listen_address",
        "listen_port",
        "interface",
        "trusted_lans",
        "queues",
        "account",
        "device",
        "runtime",
        "lock",
        "display_name",
        "uuid",
        "discovery",
        "job_lifetime",
        "acquisition_timeout",
        "response_wait",
        "memory_limit",
        "storage_limit",
    )
)


def validate_runtime(config):
    try:
        if set(config) - {OPT_IN} != RUNTIME_KEYS or type(config.get(OPT_IN, False)) is not bool:
            raise ValueError()
        address = ipaddress.IPv4Address(config["listen_address"])
        networks = [ipaddress.IPv4Network(n, strict=True) for n in config["trusted_lans"]]
        if (
            address.is_unspecified
            or address.is_multicast
            or not networks
            or any(n.prefixlen < 8 or not (n.is_private or n.is_loopback) for n in networks)
            or not any(address in n for n in networks)
        ):
            raise ValueError()
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,15}", config["interface"]):
            raise ValueError()
        if (
            not re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", config["account"])
            or config["account"] == "root"
        ):
            raise ValueError()
        queues = config["queues"]
        if (
            not isinstance(queues, list)
            or not 1 <= len(queues) <= 4
            or len(set(queues)) != len(queues)
            or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", q) for q in queues)
        ):
            raise ValueError()
        if config["device"] != {"vendor": 0x0550, "product": 0x00FF}:
            raise ValueError()
        if (
            config["runtime"] != "/run/cm205b-airscan"
            or config["lock"] != "/run/lock/cm205b-scan.lock"
        ):
            raise ValueError()
        if not re.fullmatch(r"[A-Za-z0-9 _.-]{1,63}", config["display_name"]):
            raise ValueError()
        uuid.UUID(config["uuid"].removeprefix("urn:uuid:"))
        if type(config["discovery"]) is not bool or (
            not address.is_loopback and not config["discovery"]
        ):
            raise ValueError()
        for name, low, high in (
            ("listen_port", 1024, 65535),
            ("job_lifetime", 1, 120),
            ("acquisition_timeout", 1, 240),
            ("response_wait", 1, 10),
            ("memory_limit", 1, 536870912),
            ("storage_limit", 1, 536870912),
        ):
            if type(config[name]) is not int or not low <= config[name] <= high:
                raise ValueError()
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise DeploymentError("invalid scanner configuration") from error
    return config
