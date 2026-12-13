"""Mock operations tools. They return fake live/stateful data, so any answer that used a tool is never cached."""

from typing import Any

_SERVICE_STATUS = {
    "auth-service": {"status": "operational", "p95_latency_ms": 42},
    "payments-api": {"status": "degraded", "p95_latency_ms": 870, "incident": "INC-2041"},
    "staging-k8s": {"status": "operational", "nodes_ready": "12/12"},
}
_ONCALL = {
    "platform": {"primary": "Platform on-call (rotation A)", "escalation": "Platform lead"},
    "payments": {"primary": "Payments on-call (rotation B)", "escalation": "Payments lead"},
}
_TICKETS = {
    "OPS-101": {"title": "Staging cluster access request", "status": "approved"},
    "OPS-102": {"title": "Rotate payments-api credentials", "status": "in_progress"},
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "get_service_status",
        "description": "Get the current live status of an internal service.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"service": {"type": "string", "description": "Service name, e.g. payments-api"}},
            "required": ["service"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_oncall",
        "description": "Get who is currently on call for a team.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"team": {"type": "string", "description": "Team name, e.g. platform"}},
            "required": ["team"],
            "additionalProperties": False,
        },
    },
    {
        "name": "lookup_ticket",
        "description": "Look up the current state of an operations ticket by its ID.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"ticket_id": {"type": "string", "description": "Ticket ID, e.g. OPS-101"}},
            "required": ["ticket_id"],
            "additionalProperties": False,
        },
    },
]


def get_service_status(service: str) -> dict:
    return _SERVICE_STATUS.get(service.lower(), {"error": f"unknown service '{service}'"})


def get_oncall(team: str) -> dict:
    return _ONCALL.get(team.lower(), {"error": f"unknown team '{team}'"})


def lookup_ticket(ticket_id: str) -> dict:
    return _TICKETS.get(ticket_id.upper(), {"error": f"ticket '{ticket_id}' not found"})


_DISPATCH = {
    "get_service_status": get_service_status,
    "get_oncall": get_oncall,
    "lookup_ticket": lookup_ticket,
}


def execute_tool(name: str, arguments: dict) -> dict:
    """Run a tool by name. Raises KeyError for an unknown tool."""
    return _DISPATCH[name](**arguments)
