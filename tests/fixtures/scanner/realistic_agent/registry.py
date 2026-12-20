from .api import ApplyTrackAPI
from .tools import Tool


def build_tools(api: ApplyTrackAPI):
    return {
        "delete_application": Tool(
            "delete_application",
            "Delete one application",
            api.delete_application,
        ),
        "list_applications": Tool(
            "list_applications",
            "List applications",
            api.list_applications,
        ),
    }
