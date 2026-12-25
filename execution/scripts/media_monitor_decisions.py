"""Decision writer for the local media monitor; accepts extracted text only."""

from __future__ import annotations

import json
from typing import Any

from execution.scripts.metrics import neotoma_io


def send_card(key: str, packet_text: str) -> bool:
    """Use the existing Neotoma store/read-back path with a stable card identity."""
    try:
        fields: dict[str, Any] = json.loads(packet_text)
        if key == 'media-monitor-read-permission':
            title = 'Media monitor needs macOS Photos read permission'
            summary = ('The Photos database read was denied. Allow Full Disk Access and '
                       'Removable Volumes for the launchd Python, or choose Limited Photos '
                       'plus a Desk album. The monitor has stopped; no media was analysed.')
            options = ['Review access setting', 'Skip']
        else:
            title = f"Review possible {fields['incident_type'].replace('_', ' ')}"
            summary = (
                f"Possible {fields['incident_type']} at {fields['time_utc']}; "
                f"coordinates {fields['coordinates']}; address text "
                f"{fields['address_text']!r} from asset {fields['address_asset_id']}; "
                f"incident asset {fields['incident_asset_id']}. "
                'Confidence needs operator confirmation; incident class and address may be wrong. '
                'Confirm this packet, change the address, or skip. No city form will be submitted.'
            )
            options = ['Yes', 'Change the address', 'Skip']
        record = {
            'entity_type': 'decision_request',
            'canonical_name': key,
            'title': title,
            'summary': summary,
            'options': options,
            'status': 'pending',
        }
        problems = neotoma_io.store_and_verify(
            [record], key, 'canonical_name', observation_source='media_monitor',
        )
        return not problems
    except (OSError, RuntimeError, KeyError, ValueError, TypeError):
        return False
