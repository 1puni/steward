"""Resolve emitted turn IDs only from the world's observed published history."""

import logging
import subprocess

from steward_harness.git_transport import ControllerGitTransport, GitTransportError
from steward_harness.references import published_history
from steward_harness.telegram.format import TURN_REFERENCE

log = logging.getLogger(__name__)


def turn_reference_entities(
    world: ControllerGitTransport | None, text: str,
) -> dict[str, tuple[str, str]]:
    references = set(TURN_REFERENCE.findall(text))
    if world is None or not references:
        return {}
    try:
        reader = published_history(world)
        if reader is None:
            return {}
        resolved = {}
        for reference in references:
            try:
                citation = reader.resolve(reference)
                resolved[reference] = (citation.label, citation.url)
            except ValueError:
                # Missing/ambiguous turns and unsupported remotes stay explicit.
                continue
        return resolved
    except (ValueError, OSError, subprocess.SubprocessError, GitTransportError):
        # Formatting is optional; inaccessible evidence must not block delivery.
        log.warning("World citations unavailable; preserving original references")
        return {}
