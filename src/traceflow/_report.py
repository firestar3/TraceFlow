"""Render a portable report without embedding arguments or return values."""

import json
import pkgutil
from dataclasses import asdict


def render_json(title, calls, truncated=False, *, incomplete=False):
    """Serialize the same report format for script and pytest runs."""
    data = {
        "title": title,
        "truncated": truncated,
        "calls": [asdict(call) for call in calls],
    }
    if incomplete:
        data["incomplete"] = True
    return json.dumps(data, indent=2, allow_nan=False)


def render_html(title, calls, truncated=False):
    """Return a standalone UTF-8 HTML document for calls in entry order."""
    template = pkgutil.get_data("traceflow", "_report.html").decode("utf-8")
    data = {
        "title": title,
        "truncated": truncated,
        "calls": [
            {
                "name": call.name,
                "source": f"{call.filename}:{call.lineno}",
                "depth": call.depth,
                "total": call.duration_ms,
                "self": call.self_ms,
                "error": call.exception,
            }
            for call in calls
        ],
    }
    # HTML parsers recognize </script> even inside a JSON string.
    payload = json.dumps(data, separators=(",", ":"), allow_nan=False)
    return template.replace("{{trace}}", payload.replace("<", r"\u003c"))
