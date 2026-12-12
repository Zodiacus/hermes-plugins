"""UI-only plugin: the dashboard serves data and the desktop renders it."""


def register(ctx):
    """No tools or hooks; keep the unified package loadable by the agent."""
    return None
