"""UniFi Network API MCP Server — dual mode (cloud + local)."""

import logging
from typing import Annotated, Optional, List, Union

from fastmcp import FastMCP
from pydantic import Field

from unifi_network_api_mcp.client import UniFiClient
from unifi_network_api_mcp.models import (
    ApplicationInfo,
    SitesResult,
    DevicesResult,
    DeviceDetails,
    DeviceStatistics,
    ClientsResult,
    Client,
    WiredClient,
    WirelessClient,
    VouchersResult,
    CreateVoucherRequest,
    CreateVoucherResponse,
    DeviceActionRequest,
    PortActionRequest,
    AuthorizeGuestRequest,
    UnauthorizeGuestRequest,
    ClientAction,
)
from unifi_network_api_mcp.settings import settings

logger = logging.getLogger(__name__)

# Create the MCP server
unifi_mcp = FastMCP(
    "UniFi Network API MCP Server",
    instructions=(
        "Mike London's UniFi fleet (home rack + Miller's restaurant). Before ANY "
        "UniFi operation, read the canonical references on disk: "
        "CLAUDE/platform/unifi-fleet.yaml (inventory/IPs/keys), "
        "CLAUDE/platform/unifi-kb/ (per-model refs; OPERATOR.md = the full "
        "operator playbook incl. curl patterns, Safari fetch-hook, gotchas; "
        "Restaurant_Topology.md = START for restaurant WiFi/POS). "
        "HARD RULES: no live restaurant network changes during service. "
        "Destructive mutation (pool destroy, factory reset, adopt/unadopt, mass "
        "port reconfig), firmware changes, admin/SSH changes: explicit Mike "
        "confirmation first. Read-ops/status/SMART/alert triage: proceed. Each "
        "console has its OWN API key (UDM key never authorizes UNAS)."
    ),
    dependencies=[
        "httpx>=0.27.0",
        "pydantic>=2.7.0",
        "pydantic-settings>=2.3.0",
    ],
)


# --- Cloud API data mappers ---

def _cloud_site_to_local(site: dict) -> dict:
    """Map cloud /ea/sites response to local Site model shape."""
    meta = site.get("meta", {})
    return {
        "id": site.get("siteId", ""),
        "internalReference": meta.get("name", ""),
        "name": meta.get("desc", site.get("hostId", "")),
    }


def _cloud_device_to_local(device: dict) -> dict:
    """Map cloud /ea/devices nested device to local Device model shape."""
    state_map = {
        "online": "ONLINE",
        "offline": "OFFLINE",
        "pending": "PENDING",
        "updating": "UPGRADING",
    }
    return {
        "id": device.get("id", ""),
        "name": device.get("name", ""),
        "model": device.get("model", device.get("shortname", "")),
        "macAddress": device.get("mac", device.get("id", "")),
        "ipAddress": device.get("ip", None),
        "state": state_map.get(device.get("status", "").lower(), "ONLINE"),
        "features": [],
        "interfaces": [],
    }


# --- Tools ---

@unifi_mcp.tool
async def application_info() -> dict:
    """Get general information about the UniFi Network application."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            # /ea/devices has hostName + device details; /ea/hosts does not
            devs = await client.get("devices")
            dev_list = devs.get("data", [])
            if dev_list:
                h = dev_list[0]
                devices = h.get("devices", [])
                console = devices[0] if devices else {}
                return {
                    "applicationVersion": console.get("version", "unknown"),
                    "hostName": h.get("hostName", "unknown"),
                    "model": console.get("model", "unknown"),
                    "status": console.get("status", "unknown"),
                    "firmwareStatus": console.get("firmwareStatus", "unknown"),
                    "ip": console.get("ip", "unknown"),
                    "mac": console.get("mac", "unknown"),
                    "mode": "cloud",
                }
            return {"applicationVersion": "unknown", "mode": "cloud"}
        data = await client.get("info")
        return ApplicationInfo(**data).model_dump()


@unifi_mcp.tool
async def sites() -> dict:
    """List all sites managed by this UniFi Network application."""
    async with UniFiClient() as client:
        raw_sites = await client.get_paginated("sites")
        if settings.is_cloud:
            mapped = [_cloud_site_to_local(s) for s in raw_sites]
            return {"sites": mapped, "totalCount": len(mapped), "mode": "cloud"}
        return SitesResult(sites=raw_sites, totalCount=len(raw_sites)).model_dump()


@unifi_mcp.tool
async def hosts() -> dict:
    """List all hosts (controllers/consoles) — cloud API only."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            # /ea/devices returns hosts with nested device arrays
            data = await client.get("devices")
            host_list = data.get("data", [])
            result = []
            for h in host_list:
                devices = h.get("devices", [])
                result.append({
                    "hostId": h.get("hostId", ""),
                    "hostName": h.get("hostName", ""),
                    "devices": [
                        {
                            "id": d.get("id", ""),
                            "name": d.get("name", ""),
                            "model": d.get("model", ""),
                            "ip": d.get("ip", ""),
                            "status": d.get("status", ""),
                            "version": d.get("version", ""),
                            "firmwareStatus": d.get("firmwareStatus", ""),
                            "mac": d.get("mac", ""),
                        }
                        for d in devices
                    ],
                })
            return {"hosts": result, "totalCount": len(result)}
        return {"error": "hosts endpoint is cloud-only. Use devices() for local API."}


@unifi_mcp.tool
async def devices(
    site_id: Annotated[Optional[str], Field(None, description="Site UUID (required for local mode, optional for cloud)")] = None
) -> dict:
    """List all adopted devices on a site."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            raw = await client.get_paginated("devices")
            all_devices = []
            for host_entry in raw:
                for d in host_entry.get("devices", []):
                    mapped = _cloud_device_to_local(d)
                    mapped["hostName"] = host_entry.get("hostName", "")
                    all_devices.append(mapped)
            return {"devices": all_devices, "totalCount": len(all_devices), "mode": "cloud"}
        if not site_id:
            return {"error": "site_id is required in local mode. Use sites() first to get the site UUID."}
        raw_devices = await client.get_paginated(f"sites/{site_id}/devices")
        return DevicesResult(devices=raw_devices, totalCount=len(raw_devices)).model_dump()


@unifi_mcp.tool
async def device_details(
    site_id: Annotated[str, Field(description="Site UUID")],
    device_id: Annotated[str, Field(description="Device UUID")]
) -> dict:
    """Get detailed information about a specific device."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            return {"error": "device_details requires local API mode. Cloud API does not support per-device detail queries."}
        data = await client.get(f"sites/{site_id}/devices/{device_id}")
        return DeviceDetails(**data).model_dump()


@unifi_mcp.tool
async def device_statistics(
    site_id: Annotated[str, Field(description="Site UUID")],
    device_id: Annotated[str, Field(description="Device UUID")]
) -> dict:
    """Get the latest statistics for a specific device."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            return {"error": "device_statistics requires local API mode."}
        data = await client.get(f"sites/{site_id}/devices/{device_id}/statistics/latest")
        return DeviceStatistics(**data).model_dump()


@unifi_mcp.tool
async def clients(
    site_id: Annotated[str, Field(description="Site UUID")]
) -> dict:
    """List all connected clients on a site."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            return {"error": "clients endpoint requires local API mode. Cloud API does not expose per-client data."}
        clients_data = await client.get_paginated(f"sites/{site_id}/clients")
        parsed = []
        for c in clients_data:
            ct = c.get("type")
            if ct == "WIRED":
                parsed.append(WiredClient(**c).model_dump())
            elif ct == "WIRELESS":
                parsed.append(WirelessClient(**c).model_dump())
            else:
                parsed.append(Client(**c).model_dump())
        return {"clients": parsed, "totalCount": len(parsed)}


@unifi_mcp.tool
async def client_details(
    site_id: Annotated[str, Field(description="Site UUID")],
    client_id: Annotated[str, Field(description="Client UUID")]
) -> dict:
    """Get detailed information about a specific client."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            return {"error": "client_details requires local API mode."}
        data = await client.get(f"sites/{site_id}/clients/{client_id}")
        ct = data.get("type")
        if ct == "WIRED":
            return WiredClient(**data).model_dump()
        elif ct == "WIRELESS":
            return WirelessClient(**data).model_dump()
        return Client(**data).model_dump()


@unifi_mcp.tool
async def vouchers(
    site_id: Annotated[str, Field(description="Site UUID")]
) -> dict:
    """List all hotspot vouchers for a site."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            return {"error": "vouchers requires local API mode."}
        raw = await client.get_paginated(f"sites/{site_id}/hotspot/vouchers")
        return VouchersResult(vouchers=raw, totalCount=len(raw)).model_dump()


# --- State-modifying operations (local API only) ---

@unifi_mcp.tool
async def restart_device(
    site_id: Annotated[str, Field(description="Site UUID")],
    device_id: Annotated[str, Field(description="Device UUID")]
) -> str:
    """Restart a specific device. Local API only."""
    if settings.is_cloud:
        return "restart_device requires local API mode."
    async with UniFiClient() as client:
        request = DeviceActionRequest(action="RESTART")
        await client.post(
            f"sites/{site_id}/devices/{device_id}/actions",
            json=request.model_dump()
        )
        return f"Device restart initiated for device {device_id}"


@unifi_mcp.tool
async def power_cycle_port(
    site_id: Annotated[str, Field(description="Site UUID")],
    device_id: Annotated[str, Field(description="Device UUID")],
    port_idx: Annotated[int, Field(description="Port index (1-based)", ge=1)]
) -> str:
    """Power cycle a specific port on a device. Local API only."""
    if settings.is_cloud:
        return "power_cycle_port requires local API mode."
    async with UniFiClient() as client:
        request = PortActionRequest(action="POWER_CYCLE")
        await client.post(
            f"sites/{site_id}/devices/{device_id}/interfaces/ports/{port_idx}/actions",
            json=request.model_dump()
        )
        return f"Port {port_idx} power cycle initiated on device {device_id}"


@unifi_mcp.tool
async def authorize_guest(
    site_id: Annotated[str, Field(description="Site UUID")],
    client_id: Annotated[str, Field(description="Client UUID")],
    time_limit_minutes: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Time limit in minutes (1-1000000)")
    ] = None,
    data_usage_limit_mb: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Data usage limit in MB (1-1048576)")
    ] = None,
    download_rate_limit_kbps: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Download rate limit in Kbps (2-100000)")
    ] = None,
    upload_rate_limit_kbps: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Upload rate limit in Kbps (2-100000)")
    ] = None,
) -> str:
    """Authorize guest access for a client. Local API only."""
    if settings.is_cloud:
        return "authorize_guest requires local API mode."
    try:
        if time_limit_minutes is not None:
            time_limit_minutes = int(time_limit_minutes)
        if data_usage_limit_mb is not None:
            data_usage_limit_mb = int(data_usage_limit_mb)
        if download_rate_limit_kbps is not None:
            download_rate_limit_kbps = int(download_rate_limit_kbps)
        if upload_rate_limit_kbps is not None:
            upload_rate_limit_kbps = int(upload_rate_limit_kbps)
    except ValueError as e:
        raise ValueError(f"Invalid numeric parameter: {e}")

    if time_limit_minutes is not None and not 1 <= time_limit_minutes <= 1000000:
        raise ValueError("time_limit_minutes must be between 1 and 1000000")
    if data_usage_limit_mb is not None and not 1 <= data_usage_limit_mb <= 1048576:
        raise ValueError("data_usage_limit_mb must be between 1 and 1048576")
    if download_rate_limit_kbps is not None and not 2 <= download_rate_limit_kbps <= 100000:
        raise ValueError("download_rate_limit_kbps must be between 2 and 100000")
    if upload_rate_limit_kbps is not None and not 2 <= upload_rate_limit_kbps <= 100000:
        raise ValueError("upload_rate_limit_kbps must be between 2 and 100000")

    async with UniFiClient() as client:
        request = AuthorizeGuestRequest(
            timeLimitMinutes=time_limit_minutes,
            dataUsageLimitMBytes=data_usage_limit_mb,
            rxRateLimitKbps=download_rate_limit_kbps,
            txRateLimitKbps=upload_rate_limit_kbps,
        )
        await client.post(
            f"sites/{site_id}/clients/{client_id}/actions",
            json=request.model_dump()
        )
        limits = []
        if time_limit_minutes:
            limits.append(f"time limit: {time_limit_minutes} minutes")
        if data_usage_limit_mb:
            limits.append(f"data limit: {data_usage_limit_mb} MB")
        if download_rate_limit_kbps:
            limits.append(f"download limit: {download_rate_limit_kbps} Kbps")
        if upload_rate_limit_kbps:
            limits.append(f"upload limit: {upload_rate_limit_kbps} Kbps")
        limit_str = f" with {', '.join(limits)}" if limits else ""
        return f"Guest access authorized for client {client_id}{limit_str}"


@unifi_mcp.tool
async def unauthorize_guest(
    site_id: Annotated[str, Field(description="Site UUID")],
    client_id: Annotated[str, Field(description="Client UUID")]
) -> str:
    """Revoke guest access for a client. Local API only."""
    if settings.is_cloud:
        return "unauthorize_guest requires local API mode."
    async with UniFiClient() as client:
        request = UnauthorizeGuestRequest()
        await client.post(
            f"sites/{site_id}/clients/{client_id}/actions",
            json=request.model_dump()
        )
        return f"Guest access revoked for client {client_id}"


@unifi_mcp.tool
async def create_vouchers(
    site_id: Annotated[str, Field(description="Site UUID")],
    name: Annotated[str, Field(description="Voucher note/description")],
    time_limit_minutes: Annotated[
        Union[int, str],
        Field(description="Time limit per voucher in minutes (1-1000000)")
    ],
    count: Annotated[
        Union[int, str],
        Field(1, description="Number of vouchers to create (1-1000)")
    ] = 1,
    authorized_guest_limit: Annotated[
        Union[int, str],
        Field(1, description="Number of guests per voucher (min 1)")
    ] = 1,
    data_usage_limit_mb: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Data usage limit in MB (1-1048576)")
    ] = None,
    download_rate_limit_kbps: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Download rate limit in Kbps (2-100000)")
    ] = None,
    upload_rate_limit_kbps: Annotated[
        Optional[Union[int, str]],
        Field(None, description="Upload rate limit in Kbps (2-100000)")
    ] = None,
) -> dict:
    """Create one or more hotspot vouchers. Local API only."""
    if settings.is_cloud:
        return {"error": "create_vouchers requires local API mode."}
    try:
        time_limit_minutes = int(time_limit_minutes)
        count = int(count)
        authorized_guest_limit = int(authorized_guest_limit)
        if data_usage_limit_mb is not None:
            data_usage_limit_mb = int(data_usage_limit_mb)
        if download_rate_limit_kbps is not None:
            download_rate_limit_kbps = int(download_rate_limit_kbps)
        if upload_rate_limit_kbps is not None:
            upload_rate_limit_kbps = int(upload_rate_limit_kbps)
    except ValueError as e:
        raise ValueError(f"Invalid numeric parameter: {e}")

    if not 1 <= time_limit_minutes <= 1000000:
        raise ValueError("time_limit_minutes must be between 1 and 1000000")
    if not 1 <= count <= 1000:
        raise ValueError("count must be between 1 and 1000")

    async with UniFiClient() as client:
        request = CreateVoucherRequest(
            count=count,
            name=name,
            authorizedGuestLimit=authorized_guest_limit,
            timeLimitMinutes=time_limit_minutes,
            dataUsageLimitMBytes=data_usage_limit_mb,
            rxRateLimitKbps=download_rate_limit_kbps,
            txRateLimitKbps=upload_rate_limit_kbps,
        )
        data = await client.post(
            f"sites/{site_id}/hotspot/vouchers",
            json=request.model_dump(exclude_none=True)
        )
        return CreateVoucherResponse(**data).model_dump()


@unifi_mcp.tool
async def delete_voucher(
    site_id: Annotated[str, Field(description="Site UUID")],
    voucher_id: Annotated[str, Field(description="Voucher UUID")]
) -> str:
    """Delete a specific hotspot voucher. Local API only."""
    if settings.is_cloud:
        return "delete_voucher requires local API mode."
    async with UniFiClient() as client:
        await client.delete(f"sites/{site_id}/hotspot/vouchers/{voucher_id}")
        return f"Voucher {voucher_id} deleted successfully"


@unifi_mcp.tool
async def search_devices(
    site_id: Annotated[str, Field(description="Site UUID")],
    name_pattern: Annotated[
        Optional[str],
        Field(None, description="Device name pattern (supports wildcards)")
    ] = None,
    model: Annotated[
        Optional[str],
        Field(None, description="Device model to filter by")
    ] = None,
    state: Annotated[
        Optional[str],
        Field(None, description="Device state to filter by (ONLINE, OFFLINE, etc)")
    ] = None,
) -> dict:
    """Search for devices with optional filters."""
    async with UniFiClient() as client:
        if settings.is_cloud:
            raw = await client.get_paginated("devices")
            all_devices = []
            for host_entry in raw:
                for d in host_entry.get("devices", []):
                    all_devices.append(_cloud_device_to_local(d))
            filtered = all_devices
        else:
            devices_raw = await client.get_paginated(f"sites/{site_id}/devices")
            filtered = devices_raw

        if name_pattern:
            import re
            regex_pattern = name_pattern.replace(".", r"\.").replace("*", ".*")
            regex = re.compile(regex_pattern, re.IGNORECASE)
            filtered = [d for d in filtered if regex.match(d.get("name", ""))]

        if model:
            filtered = [d for d in filtered if d.get("model") == model]

        if state:
            filtered = [d for d in filtered if d.get("state") == state]

        return {"devices": filtered, "totalCount": len(filtered)}


@unifi_mcp.tool
async def api_mode() -> dict:
    """Show the current API mode and connection info."""
    return {
        "mode": settings.api_mode,
        "base_url": settings.api_base_url,
        "controller_url": str(settings.unifi_controller_url),
        "cloud_features": "sites, hosts, devices (read-only)" if settings.is_cloud else "n/a",
        "local_features": "all (sites, devices, clients, vouchers, actions, restart, power cycle)" if not settings.is_cloud else "n/a",
        "note": "Set UNIFI_API_MODE=local and UNIFI_CONTROLLER_URL to UDM IP for full access via Tailscale" if settings.is_cloud else "Full local API access active",
    }
