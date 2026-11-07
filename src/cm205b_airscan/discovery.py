"""IPv4 DNS-SD publication with explicit lifetime and interface selection."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import ContextManager, Protocol


@dataclass(frozen=True)
class DiscoveryConfig:
    uuid: str


@dataclass(frozen=True)
class DiscoveryRecord:
    service_type: str
    instance_name: str
    ipv4_address: str
    port: int
    properties: Mapping[str, str]


class DiscoveryPublisher(Protocol):
    def publish(self, record: DiscoveryRecord) -> ContextManager[None]: ...


class ZeroconfDiscoveryPublisher:
    @contextmanager
    def publish(self, record: DiscoveryRecord) -> Iterator[None]:
        from zeroconf import IPVersion, ServiceInfo, Zeroconf

        service_name = f"{record.instance_name}.{record.service_type}"
        uuid_label = record.properties["UUID"].removeprefix("urn:uuid:")
        info = ServiceInfo(
            record.service_type,
            service_name,
            parsed_addresses=[record.ipv4_address],
            port=record.port,
            properties=dict(record.properties),
            server=f"cm205b-airscan-{uuid_label}.local.",
        )
        zeroconf = Zeroconf(interfaces=[record.ipv4_address], ip_version=IPVersion.V4Only)
        registered = False
        try:
            zeroconf.register_service(info)
            registered = True
            yield
        finally:
            if registered:
                zeroconf.unregister_service(info)
            zeroconf.close()
