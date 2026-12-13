from typing import TYPE_CHECKING

import click

from ape.cli import ape_cli_context
from ape.cli.options import network_option
from ape.logging import logger

if TYPE_CHECKING:
    from ape_cache.query import CacheQueryProvider


def get_engine() -> "CacheQueryProvider":
    from ape.utils.basemodel import ManagerAccessMixin

    return ManagerAccessMixin.query_manager.engines["cache"]


@click.group(short_help="Manage the on-disk query cache")
def cli():
    """
    Manage the on-disk query cache.

    The cache stores finalized blocks and account transactions for public
    networks. Local networks and forks are not cached.
    """


@cli.command(short_help="Initialize the query cache for a network")
@ape_cli_context()
@network_option(required=True)
def init(cli_ctx, ecosystem, network):
    """
    Create the file cache directory for a network and delete a legacy database.

    Ape does not cache local networks or forks. Pass a public network.
    ``cache.db`` is removed without reading it.
    """

    engine = get_engine()
    folder = engine.cache_folder(ecosystem.name, network.name)
    for name in ("blocks", "transactions", "accounts"):
        (folder / name).mkdir(parents=True, exist_ok=True)
    if engine.purge_legacy_database(ecosystem.name, network.name):
        logger.info(f"Removed the legacy query cache for {ecosystem.name}:{network.name}.")
    logger.success(f"Query cache ready for {ecosystem.name}:{network.name}.")


@cli.command(short_help="Purge the on-disk query cache for a network")
@ape_cli_context()
@network_option(required=True)
def purge(cli_ctx, ecosystem, network):
    """
    Delete cached blocks, transactions, and account nonce links for a network.

    This removes those directories and any legacy database. Other files in the
    network data folder are left in place.
    """

    get_engine().prune_database(ecosystem.name, network.name)
    logger.success(f"Query cache purged for {ecosystem.name}:{network.name}.")
