"""Meari IoT OpenAPI controls for live camera pan and tilt."""
from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

from .meari_inventory import _hmac_sha1
from .meari_probe_context import _endpoint, _number, _text, format_sn
from .meari_session import _object

PTZ_SPEEDS = {"up": (0, 20), "down": (0, -20), "left": (-80, 0), "right": (80, 0)}
PTZ_DIRECTIONS = (*PTZ_SPEEDS, "stop")
PTZ_MOVE_SECONDS = 0.5
PTZ_PATH = "/openapi/device/config"


def ptz_codes(row: Mapping[str, Any], capability: object) -> tuple[int, int] | None:
    """Return the SDK command pair for an explicitly capable IoT device."""
    if _number(row.get("iotType")) != 3 or (_number(row.get("protocolVersion")) or 0) < 4:
        return None

    capability = _object(capability)
    caps = _object(capability.get("caps"))
    # MeariUser.isIothub selects the separate native path for older or
    # low-power devices, and for new firmware without the IoT bit in spp.
    version = _number(capability.get("ver")) or 0
    if 6 <= version < 15 and (_number(caps.get("pwm")) or 0) > 0:
        return None
    spp = caps.get("spp")
    if version >= 15 and spp not in (None, -1, "-1") and not ((_number(spp, 0xFFFFFFFF) or 0) & 2):
        return None

    shared = any(row.get(key) in (True, "true", "1") for key in ("asFriend", "asHomeMember"))
    access = _object(row.get("shareCustomerAccess"))
    if (shared or _number(row.get("permission")) == 3) and _number(access.get("ptzControl")) != 1:
        return None
    ptz = _number(caps.get("ptz")) or 0
    ptz2 = _number(caps.get("ptz2")) or 0
    if not (ptz or ptz2):
        return None
    msc = caps.get("msc")
    multiple_cameras = isinstance(msc, (str, list)) and bool(msc) and msc != "null"
    return (841, 842) if multiple_cameras or (ptz2 and not ptz) else (807, 808)


def _decode_base64(value: str) -> bytes:
    data = "".join(value.split())
    return base64.b64decode(data + "=" * (-len(data) % 4), validate=True)


@dataclass(frozen=True)
class PtzRequest:
    """Keep credentials and device identifiers out of entity state and logs."""

    url: str
    params: Mapping[str, str] = field(repr=False)
    access_key: str = field(repr=False)
    channel_id: int
    codes: tuple[int, int]

    @classmethod
    def from_session(
        cls, raw: object, platform_config: object, row: Mapping[str, Any],
        capability: object, channel_id: int, codes: tuple[int, int],
    ) -> PtzRequest:
        config = _object(_object(_object(raw).get("miruiConfigResult")).get("result"))
        account = _object(_object(_object(raw).get("miruiTokenResult")).get("result"))
        pf_api = _object(_object(_object(platform_config).get("result")).get("pfApi"))
        platform = _object(pf_api.get("platform"))
        error = "ptz_credentials_unavailable"
        user_id = str(account.get("userID", ""))
        partner = str(config.get("partnerId", ""))
        expiry = platform.get("expireTime")
        signature = platform.get("signature")
        if (
            not re.fullmatch(r"[1-9][0-9]{0,19}", user_id) or not re.fullmatch(r"[0-9]{1,10}", partner)
            or not isinstance(expiry, (int, str)) or isinstance(expiry, bool)
            or not 0 < len(str(expiry)) <= 64
            or not isinstance(signature, str) or not 0 < len(signature) <= 8192
        ):
            raise ValueError(error)
        try:
            # _1IB.getIotInfoV2 supplies an encrypted, account-scoped signing key.
            key = base64.b64encode(f"{user_id}{partner}a{expiry}".encode())[:16]
            blob = _decode_base64(signature)
            decrypted = unpad(AES.new(key, AES.MODE_CBC, iv=key).decrypt(blob), AES.block_size)
            credentials = _object(_decode_base64(decrypted.decode().split("-", 1)[0]).decode())
            access_id = _text(credentials.get("accessid"), 1024, error)
            access_key = _text(credentials.get("accesskey"), 1024, error)
            endpoint = _endpoint(_object(pf_api.get("openapi")).get("domain"))
            serial = format_sn(_text(row.get("snNum"), 63, error))
            token = _text(row.get("deviceSignature"), 8192, error)
            timestamp = str(row.get("t", -1))
            if not serial or not re.fullmatch(r"-1|[0-9]{1,19}", timestamp):
                raise ValueError(error)
        except (ValueError, RecursionError):
            raise ValueError(error) from None

        params = {
            "accessid": access_id, "action": "set", "deviceid": serial,
            "token": token, "t": timestamp, "clientid": user_id,
        }
        if _number(_object(_object(capability).get("caps")).get("nhc")) == 1:
            params["target"] = "dormancy"
        return cls(endpoint + PTZ_PATH, params, access_key, channel_id, codes)

    def command(self, direction: str) -> tuple[str, dict[str, str], dict[str, str]]:
        if direction == "stop":
            code = self.codes[1]
            value = "{}"
        else:
            code = self.codes[0]
            pan, tilt = PTZ_SPEEDS[direction]
            value = json.dumps({"ps": pan, "ts": tilt, "zs": 0}, separators=(",", ":"))
        payload = {"code": 100001, "action": "set", "name": "iot", "iot": {str(code): value}}
        if self.channel_id:
            payload["channel"] = self.channel_id
        expires = str(int(time.time()) + 60)
        params = {
            **self.params,
            "expires": expires,
            "signature": _hmac_sha1(f"GET\n\n\n{expires}\n{PTZ_PATH}\nset", self.access_key),
            "params": base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode(),
        }
        return self.url, params, {}
