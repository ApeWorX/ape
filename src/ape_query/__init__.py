from pydantic import Field
from pydantic_settings import SettingsConfigDict

from ape.api.config import PluginConfig
from ape.plugins import Config, register


class QueryConfig(PluginConfig):
    model_config = SettingsConfigDict(env_prefix="APE_QUERY_", populate_by_name=True)

    skip_cache: list[str] = Field(default_factory=list, alias="skip-cache")


@register(Config)
def config_class() -> type[QueryConfig]:
    return QueryConfig
