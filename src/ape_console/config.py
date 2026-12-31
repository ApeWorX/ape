from pydantic import Field

from ape.api.config import PluginConfig


class ConsoleConfig(PluginConfig):
    plugins: list[str] = Field(default_factory=list)
    """Additional IPython plugins to include in your session."""
