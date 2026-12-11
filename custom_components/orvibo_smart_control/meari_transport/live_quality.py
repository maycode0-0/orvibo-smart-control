"""Resolution choices from the sanitized Meari device or channel capability."""

import re


LEGACY_RESOLUTIONS = {
    1: "360p", 2: "240p", 3: "480p", 4: "720p", 5: "1080p",
    6: "1080p · 1.5 Mbps", 7: "1080p · 2 Mbps", 8: "3 MP · 2 Mbps", 9: "3 MP · 4 Mbps",
}
MODERN_QUALITIES = {100: "标清", 101: "高清", 102: "超清", 103: "超清（档位 4）"}
EXPLICIT_STREAM_IDS = frozenset((*LEGACY_RESOLUTIONS, *MODERN_QUALITIES))


def stream_resolutions(device: dict) -> dict[int, str]:
    capability = device.get("capability")
    caps = capability.get("caps") if isinstance(capability, dict) else None
    if not isinstance(caps, dict) or caps.get("vst") == 1:
        return {}
    profiles = caps.get("bps2")
    if isinstance(profiles, dict) and profiles:
        options = {}
        for stream_id, label in MODERN_QUALITIES.items():
            detail = profiles.get(str(stream_id - 100))
            if not isinstance(detail, str):
                continue
            size = re.fullmatch(r"([1-9][0-9]{1,4})[xX×]([1-9][0-9]{1,4})(?:@[0-9.]+)?", detail)
            options[stream_id] = f"{label} · {size[1]}×{size[2]}" if size else label
        return options
    bps = caps.get("bps")
    if type(bps) is not int or not 0 < bps <= 0xFFFFFFFF:
        return {}
    return {stream_id: label for stream_id, label in LEGACY_RESOLUTIONS.items() if bps & (1 << stream_id)}
