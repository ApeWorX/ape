import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from functools import lru_cache, singledispatchmethod
from pathlib import Path
from typing import TYPE_CHECKING, Any

from eth_utils import to_hex
from evmchains import PUBLIC_CHAIN_META

from ape.api.providers import BlockAPI
from ape.api.query import AccountTransactionQuery, BlockQuery, CursorAPI, QueryEngineAPI
from ape.api.transactions import ReceiptAPI
from ape.exceptions import APINotImplementedError
from ape.logging import logger

if TYPE_CHECKING:
    try:
        # Only on Python 3.11
        from typing import Self  # type: ignore
    except ImportError:
        from typing_extensions import Self  # type: ignore


# 32-byte hex, with or without a 0x prefix. Used as an on-disk filename.
_HASH_TEXT = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


def canonical_hash(value: Any) -> str | None:
    """Return ``value`` as a lowercase ``0x`` hash, or ``None`` when it is not one.

    Filenames are this form so a hash cannot escape its directory.
    """

    if value is None:
        return None

    text = to_hex(value) if isinstance(value, bytes) else str(value).strip()
    if _HASH_TEXT.fullmatch(text) is None:
        return None

    body = text[2:] if text[:2].lower() == "0x" else text
    return "0x" + body.lower()


def detected_reorg_depth(head: int | None, safe: int | None, finalized: int | None) -> int | None:
    """Blocks behind head that are outside the reorg window.

    Prefer the safe block. Use the finalized block when the node does not
    report a safe block at or behind head. ``None`` means the depth is unknown.
    """

    if head is None or head < 0:
        return None

    for marker in (safe, finalized):
        if marker is None or marker < 0 or marker > head:
            continue

        return head - marker

    return None


def finalized_ceiling(head: int | None, finalized: int | None, reorg_depth: int) -> int | None:
    """Highest block number the cache may read or write.

    ``None`` means nothing may be cached. The ceiling is the earlier of the
    finalized block and ``head - reorg_depth``.
    """

    if head is None or finalized is None or head < 0 or finalized < 0 or reorg_depth < 0:
        return None

    depth_limit = head - reorg_depth
    if depth_limit < 0:
        return None

    return min(finalized, depth_limit)


@lru_cache(maxsize=1)
def public_chain_ids() -> set[int]:
    """Chain IDs of public networks known to Ape."""

    ids: set[int] = set()
    for networks in PUBLIC_CHAIN_META.values():
        for meta in networks.values():
            if not isinstance(meta, dict) or "chainId" not in meta:
                continue

            try:
                ids.add(int(meta["chainId"]))
            except (TypeError, ValueError):
                continue

    return ids


def network_caches_finalized_data(network: Any) -> bool:
    """True when ``network`` is a public chain whose history is not rewindable.

    Local networks and forks are excluded. Finality on those networks is not
    permanent: snapshots, rewinds, and mined fork blocks all change it.
    """

    if network is None or getattr(network, "is_dev", False):
        return False

    try:
        chain_id = int(network.chain_id)
    except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
        logger.debug(f"Query cache could not read the chain id: {err}")
        return False

    return chain_id in public_chain_ids()


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` by renaming a sibling tempfile into place.

    An interrupted write leaves the tempfile, not a truncated ``path``.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict | None:
    if not path.is_file():
        return None

    try:
        payload = json.loads(path.read_text(encoding="utf8"))
    except (OSError, json.JSONDecodeError):
        return None

    if not isinstance(payload, dict):
        return None

    return payload


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None

    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _account_key(account: Any) -> str | None:
    if account is None:
        return None

    text = account.hex() if isinstance(account, bytes) else str(account).strip().lower()
    text = text.removeprefix("0x")

    if len(text) != 40:
        return None

    try:
        int(text, 16)
    except ValueError:
        return None

    return "0x" + text


def _index_hash(path: Path) -> str | None:
    """Hash named by a symlink's target filename."""

    if not path.is_symlink():
        return None

    try:
        return canonical_hash(Path(path.readlink()).name)
    except OSError:
        return None


def link_index(path: Path, target: Path, label: str) -> None:
    """Point ``path`` at ``target`` with a relative symlink.

    The hash file stays in place. Replacing the link with a different hash warns.
    """

    new_hash = canonical_hash(target.name)
    if new_hash is None or not target.is_file():
        return

    relative = Path(os.path.relpath(target, start=path.parent))
    if path.is_symlink():
        try:
            current = Path(path.readlink())
        except OSError:
            current = None

        if current == relative:
            return

        current_hash = canonical_hash(current.name) if current is not None else None
        if current_hash and current_hash != new_hash:
            logger.warning(
                f"Query cache index for {label} changed from {current_hash} to {new_hash}."
            )

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        if temporary.is_symlink() or temporary.exists():
            temporary.unlink()

        temporary.symlink_to(relative)
        temporary.replace(path)
    except OSError as err:
        logger.debug(f"Query cache could not link {label}: {err}")
        if temporary.is_symlink() or temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def _block_index_hash(root: Path, number: int) -> str | None:
    """Hash named by ``blocks/.number/<number>`` when that path is a symlink."""

    digest = _index_hash(root / "blocks" / ".number" / str(number))
    if digest is None or not (root / "blocks" / digest).is_file():
        return None

    return digest


def contiguous_ranges(indices: list[int], step: int = 1) -> Iterator[tuple[int, int]]:
    """Yield inclusive runs of sorted ``indices``.

    A run joins values that are ``step`` apart. ``step`` 1 joins neighbors.
    """

    if not indices:
        return

    run_start = previous = indices[0]
    for index in indices[1:]:
        if index == previous + step:
            previous = index
            continue

        yield run_start, previous
        run_start = previous = index

    yield run_start, previous


class _BaseCursor(CursorAPI):
    cache_root: Path

    # ``total_time`` comes from ``CursorAPI``: ``len(query) * time_per_row``,
    # which counts the inclusive span and honors ``step=``.

    @property
    def time_per_row(self) -> float:
        return 0.01  # 10ms per row to parse a file with Pydantic


class BlockCursor(_BaseCursor):
    query: BlockQuery

    def shrink(self, start_index: int | None = None, end_index: int | None = None) -> "Self":
        copy = self.model_copy(deep=True)

        if start_index is not None:
            copy.query.start_block = start_index

        if end_index is not None:
            copy.query.stop_block = end_index

        return copy

    def as_model_iter(self) -> Iterator[BlockAPI]:
        decode_block = self.provider.network.ecosystem.decode_block
        step = self.query.step or 1
        for number in range(self.query.start_block, self.query.stop_block + 1, step):
            block = _load_cached_block(self.cache_root, number, decode_block)
            if block is None:
                # The index was missing or did not match the blob. Ask the node
                # rather than returning a hole or a block for the wrong hash.
                yield self.provider.get_block(number)
                continue

            yield block


class AccountTransactionCursor(_BaseCursor):
    query: AccountTransactionQuery
    ceiling: int

    def shrink(self, start_index: int | None = None, end_index: int | None = None) -> "Self":
        copy = self.model_copy(deep=True)

        if start_index is not None:
            copy.query.start_nonce = start_index

        if end_index is not None:
            copy.query.stop_nonce = end_index

        return copy

    def as_model_iter(self) -> Iterator[ReceiptAPI]:
        ecosystem = self.provider.network.ecosystem
        account = self.query.account
        for nonce in range(self.query.start_nonce, self.query.stop_nonce + 1):
            receipt = _load_cached_receipt(self.cache_root, account, nonce, ecosystem)
            if receipt is None or int(receipt.block_number) > self.ceiling:
                yield from self.provider.get_transactions_by_account_nonce(account, nonce, nonce)
                continue

            yield receipt


def _load_cached_block(root: Path, number: int, decode_block) -> BlockAPI | None:
    digest = _block_index_hash(root, number)
    if digest is None:
        return None

    payload = read_json(root / "blocks" / digest)
    if payload is None:
        return None

    try:
        block = decode_block(payload)
    except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
        logger.debug(f"Skipping unreadable cached block {number}: {err}")
        return None

    if getattr(block, "number", None) is None or int(block.number) != number:
        return None

    if canonical_hash(getattr(block, "hash", None)) != digest:
        return None

    return block


def _cached_receipt_payload(root: Path, account: Any, nonce: int) -> tuple[str, dict] | None:
    key = _account_key(account)
    if key is None:
        return None

    index = root / "accounts" / key / ".nonce" / str(nonce)
    digest = _index_hash(index)
    if digest is None:
        return None

    blob = root / "transactions" / digest
    payload = read_json(blob)
    if payload is None:
        return None

    return digest, payload


def _load_cached_receipt(root: Path, account: Any, nonce: int, ecosystem) -> ReceiptAPI | None:
    opened = _cached_receipt_payload(root, account, nonce)
    if opened is None:
        return None

    digest, payload = opened

    transaction = payload.get("transaction")
    merged = dict(transaction) if isinstance(transaction, dict) else {}
    merged.update(payload)
    try:
        receipt = ecosystem.decode_receipt(merged)
    except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
        logger.debug(f"Skipping unreadable cached transaction {digest}: {err}")
        return None

    if canonical_hash(getattr(receipt, "txn_hash", None)) != digest:
        return None

    if _int_or_none(getattr(receipt.transaction, "nonce", None)) != nonce:
        return None

    return receipt


def _block_payload(block: BlockAPI) -> str | None:
    try:
        # ``transactions`` loads full transaction objects from the node.
        # ``transaction_hashes`` is stored data and stays in the payload.
        return block.model_dump_json(exclude={"transactions"})
    except APINotImplementedError:
        try:
            return block.model_dump_json(exclude={"transactions", "size"})
        except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
            logger.debug(f"Could not serialize block {block.number}: {err}")
            return None
    except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
        logger.debug(f"Could not serialize block {block.number}: {err}")
        return None


def _store_block(root: Path, block: BlockAPI) -> bool:
    number = _int_or_none(getattr(block, "number", None))
    digest = canonical_hash(getattr(block, "hash", None))
    if number is None or digest is None:
        return False

    blob = root / "blocks" / digest
    if not blob.is_file():
        payload = _block_payload(block)
        if payload is None:
            return False

        atomic_write(blob, payload)

    link_index(root / "blocks" / ".number" / str(number), blob, f"block {number}")
    return True


def _store_receipt(root: Path, receipt: ReceiptAPI, account: Any) -> bool:
    key = _account_key(account)
    digest = canonical_hash(getattr(receipt, "txn_hash", None))
    nonce = _int_or_none(getattr(getattr(receipt, "transaction", None), "nonce", None))
    block_number = _int_or_none(getattr(receipt, "block_number", None))
    if key is None or digest is None or nonce is None or block_number is None:
        return False

    try:
        payload = receipt.model_dump_json()
    except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
        logger.debug(f"Could not serialize transaction {digest}: {err}")
        return False

    blob = root / "transactions" / digest
    if not blob.is_file():
        atomic_write(blob, payload)

    link_index(root / "accounts" / key / ".nonce" / str(nonce), blob, f"nonce {nonce} of {key}")
    return True


class _CachingBlockCursor(CursorAPI):
    """Read a block cursor, and store each settled block as it is read."""

    query: BlockQuery
    inner: CursorAPI
    cache_root: Path
    ceiling: int

    def shrink(self, start_index: int | None = None, end_index: int | None = None) -> "Self":
        inner = self.inner.shrink(start_index=start_index, end_index=end_index)
        return self.model_copy(update={"inner": inner, "query": inner.query})

    @property
    def total_time(self) -> float:
        return self.inner.total_time

    @property
    def time_per_row(self) -> float:
        return self.inner.time_per_row

    def as_model_iter(self) -> Iterator[BlockAPI]:
        for block in self.inner.as_model_iter():
            number = _int_or_none(getattr(block, "number", None))
            if number is not None and number <= self.ceiling:
                try:
                    _store_block(self.cache_root, block)
                except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
                    logger.debug(f"Query cache did not record block {number}: {err}")

            yield block


class _CachingReceiptCursor(CursorAPI):
    """Read an account-transaction cursor, and store each settled receipt as it is read."""

    query: AccountTransactionQuery
    inner: CursorAPI
    cache_root: Path
    ceiling: int

    def shrink(self, start_index: int | None = None, end_index: int | None = None) -> "Self":
        inner = self.inner.shrink(start_index=start_index, end_index=end_index)
        return self.model_copy(update={"inner": inner, "query": inner.query})

    @property
    def total_time(self) -> float:
        return self.inner.total_time

    @property
    def time_per_row(self) -> float:
        return self.inner.time_per_row

    def as_model_iter(self) -> Iterator[ReceiptAPI]:
        account = self.query.account
        for receipt in self.inner.as_model_iter():
            block_number = _int_or_none(getattr(receipt, "block_number", None))
            if block_number is not None and block_number <= self.ceiling:
                try:
                    _store_receipt(self.cache_root, receipt, account)
                except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
                    logger.debug(f"Query cache did not record transaction {block_number}: {err}")

            yield receipt


class CacheQueryProvider(QueryEngineAPI):
    """
    Query engine that reads and writes finalized blocks and account transactions.

    Bodies are stored by hash under the network data folder.
    ``blocks/.number/<number>`` and ``accounts/<address>/.nonce/<nonce>`` are
    relative symlinks and may be replaced.
    The cache is used only on public networks, and only at or below the
    earlier of the finalized block and ``head - reorg_depth``.
    ``reorg_depth`` is ``cache.<ecosystem>.<network>.reorg_depth``.
    When that is unset, it is the distance from head to the safe block.
    ``cache.<ecosystem>.<network>.enabled`` turns one network on or off.
    """

    execute = singledispatchmethod(QueryEngineAPI.execute)

    @property
    def cache_settings(self):
        from ape_cache.config import CacheConfig

        config = self.config_manager.get_config("cache")
        if isinstance(config, CacheConfig):
            return config

        return CacheConfig()

    def _caching_active(self) -> bool:
        settings = self.cache_settings
        override = self._network_enabled(settings)
        if override is not None:
            return override

        return bool(getattr(settings, "enabled", True))

    def _network_enabled(self, settings: Any) -> bool | None:
        from ape_cache.config import network_cache_enabled

        network = self._connected_network()
        if network is None:
            return None

        try:
            ecosystem_name = network.ecosystem.name
            network_name = network.name
        except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
            logger.debug(f"Query cache could not name the connected network: {err}")
            return None

        return network_cache_enabled(settings, ecosystem_name, network_name)

    def _connected_network(self) -> Any:
        try:
            return self.provider.network
        except Exception:  # noqa: BLE001 - a bad cache must not abort the caller
            return None

    def _block_number(self, block_id: str) -> int | None:
        try:
            block = self.provider.get_block(block_id)
        except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
            logger.debug(f"Query cache could not read the {block_id} block: {err}")
            return None

        return _int_or_none(getattr(block, "number", None))

    def _prepare_cache(self) -> int | None:
        """Return the highest block number this call may cache.

        Deletes a legacy database when the connected network is eligible,
        including when this particular node cannot currently report finality.
        """

        from ape_cache.config import warn_global_reorg_depth

        if not self._caching_active():
            return None

        network = self._connected_network()
        if not network_caches_finalized_data(network):
            return None

        self._purge_connected_legacy_database()
        settings = self.cache_settings
        warn_global_reorg_depth(settings)
        head = self._block_number("latest")
        finalized = self._block_number("finalized")
        setting = self._network_reorg_depth(settings)
        if not setting.accepted:
            return None

        if setting.blocks is None:
            safe = self._block_number("safe") if head is not None else None
            depth = detected_reorg_depth(head, safe, finalized)
        else:
            depth = setting.blocks

        if depth is None:
            return None

        return finalized_ceiling(head, finalized, depth)

    def _network_reorg_depth(self, settings: Any):
        from ape_cache.config import NetworkReorgDepth, network_reorg_depth

        network = self._connected_network()
        if network is None:
            return NetworkReorgDepth()

        try:
            ecosystem_name = network.ecosystem.name
            network_name = network.name
        except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
            logger.debug(f"Query cache could not name the connected network: {err}")
            return NetworkReorgDepth()

        return network_reorg_depth(settings, ecosystem_name, network_name)

    def cache_folder(
        self, ecosystem_name: str | None = None, network_name: str | None = None
    ) -> Path:
        if ecosystem_name is None or network_name is None:
            ecosystem_name = self.provider.network.ecosystem.name
            network_name = self.provider.network.name

        # ``~/.ape/<ecosystem>/<network>``. Block and transaction bodies live here
        # next to the rest of that network's data.
        return self.config_manager.DATA_FOLDER / ecosystem_name / network_name

    def legacy_database_path(self, ecosystem_name: str, network_name: str) -> Path:
        """Path of the old per-network SQLite cache, ``cache.db``.

        This path is the file for ``network_name`` itself. Older fork queries
        wrote the upstream network's database, so pass that network to reach it.
        """

        return self.config_manager.DATA_FOLDER / ecosystem_name / network_name / "cache.db"

    @staticmethod
    def find_ranges(
        index_folder: Path, start: int = 0, end: int = -1, step: int = 1
    ) -> Iterator[tuple[int, int]]:
        """Yield inclusive runs of cached indexes that exist inside ``[start, end]``.

        Only indexes on the ``step`` grid from ``start`` count, and a run joins
        indexes that are ``step`` apart.
        """

        if not index_folder.is_dir():
            return

        indices = sorted(int(path.name) for path in index_folder.iterdir() if path.name.isdigit())
        indices = [
            index
            for index in indices
            if index >= start and (end == -1 or index <= end) and (index - start) % step == 0
        ]
        yield from contiguous_ranges(indices, step)

    def _finalized_nonce_runs(
        self, account: Any, start: int, stop: int, ceiling: int
    ) -> Iterator[tuple[int, int]]:
        key = _account_key(account)
        if key is None:
            return

        folder = self.cache_folder() / "accounts" / key / ".nonce"
        if not folder.is_dir():
            return

        eligible: list[int] = []
        root = self.cache_folder()
        for path in folder.iterdir():
            if not path.name.isdigit() or not path.is_symlink():
                continue

            nonce = int(path.name)
            if nonce < start or nonce > stop:
                continue

            opened = _cached_receipt_payload(root, key, nonce)
            if opened is None:
                continue

            _digest, payload = opened
            block_number = _int_or_none(payload.get("block_number"))
            # A missing body or block number is a hole. Leave it for another engine.
            if block_number is None or block_number > ceiling:
                continue

            eligible.append(nonce)

        yield from contiguous_ranges(sorted(eligible))

    def _covered_block_numbers(self, root: Path, start: int, stop: int) -> list[int]:
        """Block numbers in ``[start, stop]`` whose index points at a hash file."""

        folder = root / "blocks" / ".number"
        if not folder.is_dir():
            return []

        covered: list[int] = []
        for path in folder.iterdir():
            if not path.is_symlink() or not path.name.isdigit():
                continue

            number = int(path.name)
            if number < start or number > stop:
                continue

            digest = _block_index_hash(root, number)
            if digest is None or not (root / "blocks" / digest).is_file():
                continue

            covered.append(number)

        return sorted(covered)

    @execute.register
    def exec_block_query(self, query: BlockQuery) -> Iterator[BlockCursor]:
        ceiling = self._prepare_cache()
        if ceiling is None:
            return

        stop = min(query.stop_block, ceiling)
        if stop < query.start_block:
            return

        root = self.cache_folder()
        step = query.step or 1
        try:
            numbers = [
                number
                for number in self._covered_block_numbers(root, query.start_block, stop)
                if (number - query.start_block) % step == 0
            ]
        except OSError:
            return

        for start, end in contiguous_ranges(numbers, step):
            yield BlockCursor(query=query, cache_root=root).shrink(start, end)

    @execute.register
    def exec_account_transaction_query(
        self, query: AccountTransactionQuery
    ) -> Iterator[AccountTransactionCursor]:
        ceiling = self._prepare_cache()
        if ceiling is None:
            return

        root = self.cache_folder()
        try:
            ranges = list(
                self._finalized_nonce_runs(
                    query.account, query.start_nonce, query.stop_nonce, ceiling
                )
            )
        except OSError:
            return

        for start, end in ranges:
            yield AccountTransactionCursor(query=query, cache_root=root, ceiling=ceiling).shrink(
                start, end
            )

    def cache(self, result: Any) -> None:
        query = getattr(result, "query", None)
        if not isinstance(query, (BlockQuery, AccountTransactionQuery)):
            return

        ceiling = self._prepare_cache()
        if ceiling is None:
            return

        # A real query result is a list of cursors. Wrap those cursors so each
        # row is stored as the caller reads it. Reading them here would fetch
        # the chain twice: once to fill the cache, and again to build the frame.
        # Callers that already have the rows (and no ``cursors``) are stored now.
        cursors = getattr(result, "cursors", None)
        try:
            if cursors is None:
                if isinstance(query, BlockQuery):
                    self._cache_blocks(result, ceiling)
                else:
                    self._cache_receipts(result, ceiling)
                return

            root = self.cache_folder()
            for index, cursor in enumerate(cursors):
                if isinstance(
                    cursor,
                    (
                        BlockCursor,
                        AccountTransactionCursor,
                        _CachingBlockCursor,
                        _CachingReceiptCursor,
                    ),
                ):
                    # Already on disk, or already wrapped.
                    continue

                if type(cursor).as_dataframe is not CursorAPI.as_dataframe:
                    # The engine builds its own frame without models. Keep that path.
                    continue

                if isinstance(query, BlockQuery):
                    cursors[index] = _CachingBlockCursor(
                        query=cursor.query, inner=cursor, cache_root=root, ceiling=ceiling
                    )
                else:
                    cursors[index] = _CachingReceiptCursor(
                        query=cursor.query, inner=cursor, cache_root=root, ceiling=ceiling
                    )
        except Exception as err:  # noqa: BLE001 - a bad cache must not abort the caller
            # A broken cache must not fail the query that produced the rows.
            logger.debug(f"Query cache did not record results: {err}")

    def _cache_blocks(self, result: Any, ceiling: int) -> None:
        root = self.cache_folder()
        for block in result.as_model_iter():
            number = _int_or_none(getattr(block, "number", None))
            if number is None or number > ceiling:
                continue

            _store_block(root, block)

    def _cache_receipts(self, result: Any, ceiling: int) -> None:
        root = self.cache_folder()
        account = result.query.account
        for receipt in result.as_model_iter():
            block_number = _int_or_none(getattr(receipt, "block_number", None))
            if block_number is None or block_number > ceiling:
                continue

            _store_receipt(root, receipt, account)

    def store_block(
        self,
        block: BlockAPI,
        ecosystem_name: str | None = None,
        network_name: str | None = None,
    ) -> bool:
        return _store_block(self.cache_folder(ecosystem_name, network_name), block)

    def store_receipt(
        self,
        receipt: ReceiptAPI,
        account: Any,
        ecosystem_name: str | None = None,
        network_name: str | None = None,
    ) -> bool:
        return _store_receipt(self.cache_folder(ecosystem_name, network_name), receipt, account)

    def _purge_connected_legacy_database(self) -> None:
        try:
            network = self.provider.network
            ecosystem_name = network.ecosystem.name
            network_name = network.name
        except Exception:  # noqa: BLE001 - a bad cache must not abort the caller
            return

        if self.purge_legacy_database(ecosystem_name, network_name):
            logger.info(f"Removed the legacy query cache for {ecosystem_name}:{network_name}.")

    def purge_legacy_database(self, ecosystem_name: str, network_name: str) -> bool:
        """Delete the old SQLite query cache for one network.

        The database is ``cache.db``. Nothing in it is read or imported.
        ``cache.db.migrated`` copies and SQLite sidecar files are removed too.
        A network whose name ends in ``-fork`` does not delete the upstream file.
        """

        database = self.legacy_database_path(ecosystem_name, network_name)
        candidates = [
            database,
            database.with_name(f"{database.name}-journal"),
            database.with_name(f"{database.name}-wal"),
            database.with_name(f"{database.name}-shm"),
            *database.parent.glob("cache.db.migrated*"),
        ]
        removed = False
        for candidate in candidates:
            if not candidate.is_file():
                continue

            try:
                candidate.unlink()
            except OSError as err:
                logger.warning(f"Could not remove legacy query cache {candidate}: {err}")
                continue

            removed = True

        return removed

    def prune_database(self, ecosystem_name: str, network_name: str) -> None:
        """
        Remove the file cache and any legacy database for one network.

        Args:
            ecosystem_name (str): Name of the ecosystem (ex: ethereum).
            network_name (str): Name of the network (ex: mainnet). Pass the
              upstream network to remove a database that fork queries wrote.
        """

        root = self.cache_folder(ecosystem_name, network_name)
        # The network folder also holds contract caches, so only these directories
        # are removed.
        for name in ("blocks", "transactions", "accounts"):
            path = root / name
            if path.is_dir():
                shutil.rmtree(path)

        self.purge_legacy_database(ecosystem_name, network_name)
