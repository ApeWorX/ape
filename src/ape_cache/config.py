from contextvars import ContextVar
from pathlib import Path
from typing import Any, NamedTuple, cast

from pydantic import Field, model_validator
from pydantic_settings import SettingsConfigDict

from ape.api.config import PluginConfig
from ape.logging import logger

_WARNED_ENABLED_VALUES: set[str] = set()
_WARNED_REORG_DEPTHS: set[str] = set()
_WARNED_GLOBAL_REORG_DEPTH = False
_WARNED_UNUSED_SIZE = False
# Set while ``from_overrides`` merges defaults, so a filled-in ``size`` is not a user value.
_SIZE_OVERRIDES: ContextVar[dict[str, Any] | None] = ContextVar(
    "cache_size_overrides", default=None
)


class NetworkReorgDepth(NamedTuple):
    """One network's ``reorg_depth`` setting.

    ``blocks is None`` means the network did not set one, so the engine measures
    the distance from head to the safe block. ``accepted`` is false when the
    configured value cannot be used. That network is not cached.
    """

    blocks: int | None = None
    accepted: bool = True


class CacheNetworkConfig(PluginConfig):
    """Settings for one network under ``cache:``."""

    enabled: bool | None = None
    """
    ``False`` skips this network. ``True`` caches it even when the top-level
    ``cache.enabled`` is false. ``None`` follows ``cache.enabled``.
    """

    reorg_depth: int | None = Field(default=None, ge=0)
    """
    Do not read or write blocks newer than ``head - reorg_depth``.
    ``None`` measures the distance from head to the safe block.
    The finalized block is also a limit: the cache stops at the earlier of the two.
    """

    model_config = SettingsConfigDict(extra="allow", env_prefix="APE_CACHE_")


class CacheConfig(PluginConfig):
    # TODO: Remove ``size`` in v1.0. The file cache does not use it.
    size: int = 1024**3  # 1 GiB
    """
    Unused. Kept so an existing ``cache.size`` setting still loads.
    Ape warns once when it is set. The field will be removed in v1.0.
    """

    enabled: bool = True
    """
    Read and write the on-disk query cache.
    A network can override this with ``cache.<ecosystem>.<network>.enabled``.
    """

    model_config = SettingsConfigDict(extra="allow", env_prefix="APE_CACHE_")

    @classmethod
    def from_overrides(
        cls,
        overrides: dict,
        plugin_name: str | None = None,
        project_path: Path | None = None,
    ) -> "CacheConfig":
        token = _SIZE_OVERRIDES.set(overrides if isinstance(overrides, dict) else {})
        try:
            return cast(
                "CacheConfig",
                super().from_overrides(
                    overrides, plugin_name=plugin_name, project_path=project_path
                ),
            )
        finally:
            _SIZE_OVERRIDES.reset(token)

    @model_validator(mode="after")
    def _warn_when_size_is_set(self) -> "CacheConfig":
        # ``from_overrides`` fills ``size`` from the default before validation.
        # The raw mapping is the user config. A direct value or ``APE_CACHE_SIZE``
        # shows up in ``model_fields_set`` instead.
        overrides = _SIZE_OVERRIDES.get()
        if overrides is None:
            configured = "size" in self.model_fields_set
        else:
            configured = "size" in overrides

        if configured:
            warn_unused_cache_size()

        return self


def _config_names(name: str) -> tuple[str, ...]:
    # Config files use both ``mainnet-fork`` and ``mainnet_fork``.
    return tuple(dict.fromkeys((name, name.replace("-", "_"), name.replace("_", "-"))))


def _config_child(node: Any, name: str) -> Any | None:
    names = _config_names(name)
    if isinstance(node, dict):
        for candidate in names:
            if candidate in node:
                return node[candidate]
        return None

    extra = getattr(node, "__pydantic_extra__", None) or {}
    fields = getattr(type(node), "model_fields", {})
    for candidate in names:
        if candidate in extra:
            return extra[candidate]
        if candidate in fields:
            return getattr(node, candidate)

    return None


def _coerce_enabled(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False

    key = repr(value)
    if key not in _WARNED_ENABLED_VALUES:
        _WARNED_ENABLED_VALUES.add(key)
        logger.warning(
            f"Unrecognized query-cache enabled value {key}. That network will not be cached."
        )

    return False


def network_cache_enabled(
    config: Any, ecosystem_name: str | None, network_name: str | None
) -> bool | None:
    """Return one network's ``enabled`` override.

    ``None`` means the network does not set it, so the top-level
    ``cache.enabled`` applies. Ecosystem and network names may use either
    hyphens or underscores.
    """

    if not ecosystem_name or not network_name:
        return None

    ecosystem = _config_child(config, ecosystem_name)
    if ecosystem is None:
        return None

    network = _config_child(ecosystem, network_name)
    if network is None:
        return None

    if isinstance(network, dict):
        if "enabled" not in network:
            return None
        return _coerce_enabled(network["enabled"])

    if isinstance(network, CacheNetworkConfig):
        if "enabled" not in network.model_fields_set:
            return None
        return network.enabled

    if not hasattr(network, "enabled"):
        return None

    return _coerce_enabled(network.enabled)


def _coerce_reorg_depth(value: Any) -> int:
    # ``bool`` is an ``int`` subclass. A boolean is not a block distance.
    if isinstance(value, bool):
        raise ValueError(repr(value))  # noqa: TRY004 - rejected depths are ValueError

    if isinstance(value, int):
        if value < 0:
            raise ValueError(repr(value))

        return value

    if isinstance(value, str):
        text = value.strip()
        if text.removeprefix("+").isdigit():
            return int(text)

    raise ValueError(repr(value))


def _warn_reorg_depth(ecosystem_name: str, network_name: str, value: Any) -> None:
    key = f"{ecosystem_name}:{network_name}:{value!r}"
    if key in _WARNED_REORG_DEPTHS:
        return

    _WARNED_REORG_DEPTHS.add(key)
    logger.warning(
        f"Unrecognized query-cache reorg_depth {value!r} for {ecosystem_name}:{network_name}. "
        "That network will not be cached."
    )


def warn_unused_cache_size() -> None:
    """Warn once that ``cache.size`` is unused and will be removed."""

    global _WARNED_UNUSED_SIZE
    if _WARNED_UNUSED_SIZE:
        return

    _WARNED_UNUSED_SIZE = True
    logger.warning("cache.size is unused and will be removed in a future version of Ape.")


def warn_global_reorg_depth(config: Any) -> None:
    """Warn once when ``cache.reorg_depth`` is set.

    The depth is per network. A top-level value is ignored.
    """

    global _WARNED_GLOBAL_REORG_DEPTH
    if _WARNED_GLOBAL_REORG_DEPTH:
        return

    extra = getattr(config, "__pydantic_extra__", None) or {}
    if "reorg_depth" not in extra and "reorg-depth" not in extra:
        return

    _WARNED_GLOBAL_REORG_DEPTH = True
    logger.warning(
        "cache.reorg_depth is ignored. Set cache.<ecosystem>.<network>.reorg_depth, "
        "or leave it unset to measure the distance from head to the safe block."
    )


def network_reorg_depth(
    config: Any, ecosystem_name: str | None, network_name: str | None
) -> NetworkReorgDepth:
    """Return one network's ``reorg_depth``.

    ``NetworkReorgDepth(None)`` means the network does not set it, so the engine
    measures the distance from head to the safe block. Ecosystem and network
    names may use either hyphens or underscores. An unrecognized value is
    rejected and that network is not cached.
    """

    if not ecosystem_name or not network_name:
        return NetworkReorgDepth()

    ecosystem = _config_child(config, ecosystem_name)
    if ecosystem is None:
        return NetworkReorgDepth()

    network = _config_child(ecosystem, network_name)
    if network is None:
        return NetworkReorgDepth()

    if isinstance(network, dict):
        if "reorg_depth" not in network:
            return NetworkReorgDepth()

        raw = network["reorg_depth"]
    elif isinstance(network, CacheNetworkConfig):
        if "reorg_depth" not in network.model_fields_set:
            return NetworkReorgDepth()

        raw = network.reorg_depth
    elif not hasattr(network, "reorg_depth"):
        return NetworkReorgDepth()
    else:
        raw = network.reorg_depth

    if raw is None:
        return NetworkReorgDepth()

    try:
        return NetworkReorgDepth(_coerce_reorg_depth(raw))
    except ValueError:
        _warn_reorg_depth(ecosystem_name, network_name, raw)
        return NetworkReorgDepth(accepted=False)
