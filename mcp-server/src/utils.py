import json


def format_error_response(error_message: str) -> str:
    """Format error responses consistently as JSON strings."""
    return json.dumps({"success": False, "error": error_message})
