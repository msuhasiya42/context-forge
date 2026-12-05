"""Read the integration catalog from developer-owned YAML."""

from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import TypeAdapter

from contextforge.core.entities.integration import Integration


def load_integrations(path: Path) -> dict[str, Integration]:
    entries = TypeAdapter(list[Integration]).validate_python(
        yaml.safe_load(path.read_text(encoding="utf-8"))
    )
    integrations = {entry.integration_id: entry for entry in entries}
    if len(integrations) != len(entries):
        raise ValueError("The integration catalog contains duplicate IDs.")
    for entry in entries:
        endpoints = (entry.server_url, entry.auth.authorization_endpoint, entry.auth.token_endpoint)
        if any(urlsplit(url).scheme != "https" or not urlsplit(url).hostname for url in endpoints):
            raise ValueError("Integration endpoints must be HTTPS URLs.")
    return integrations
