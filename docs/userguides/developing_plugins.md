# Developing Plugins

Your plugin project can be any type of python project, so long as its package name starts with `ape-` (such as `ape-ethereum`).
The module and plugin directory names must start with `ape_` (such as `ape_ethereum`).
To create an `ape` plugin, implement one or more API classes from the `ape.api` namespace and/or add key
`ape_cli_subcommands` to your entry-points list in your project's `setup.py` (or `pyproject.toml`), depending on what type of plugin you want to create.
This guide is intended to assist in both of those use cases.

The following is a list of example plugins to use as a reference when developing plugins:

- [the Solidity plugin](https://github.com/apeworx/ape-solidity), an example `CompilerAPI`
- [the Infura plugin](https://github.com/apeworx/ape-infura), an example `ProviderAPI`
- [the Trezor plugin](https://github.com/apeworx/ape-trezor), an example `AccountAPI`
- [the Tokenlists plugin](https://github.com/apeworx/ape-tokens), an example CLI Extension

## Initialize a Plugin Project

As previously mentioned, a plugin project is merely a python project.
However, you can optionally use this [project template](https://github.com/ApeWorX/project-template) for initializing your plugin.

```{note}
This template is primarily designed for plugins built within the ApeWorX team organization; not everything may apply.
```

It is okay to delete anything that does not work or that you don't find helpful.
The template may be good to follow if you want to keep your plugin of similar quality to plugins developed by the ApeWorX team.

## Implementing API Classes

API classes (classes from the `ape.api` namespace) are primarily composed of abstract methods and properties that plugins must implement.
A benefit of the plugin system is that each plugin can implement these however they need, so long as they conform to the API interface.
Two plugins with the same API may do entirely different things and yet be interchangeable in their usage.

To implement an API, import its class and use it as a base-class in your implementation class.

```{warning}
The plugin will fail to work properly if you do not implement all the abstract methods.
```

```python
from ape.api import ProviderAPI
from web3 import Web3, HTTPProvider


class MyProvider(ProviderAPI):
    _web3: Web3 = None  # type: ignore

    def connect(self):
        self._web3 = Web3(HTTPProvider(str("https://localhost:1337")))

    """Implement rest of abstract methods"""
```

### Registering API Classes

Once you have finished implementing your API classes, you need to register them using the [@plugins.register](../methoddocs/plugins.html#ape.plugins.register) method decorator.

```python
from ape import plugins


# Here, we register our provider plugin so we can use it in 'ape'.
@plugins.register(plugins.ProviderPlugin)
def providers():
    # NOTE: By keeping this import local, we avoid slower plugin load times.
    from ape_my_plugin.provider import MyProvider

    # NOTE: 'MyProvider' defined in a prior code-block.
    yield "ethereum", "local", MyProvider
```

This decorator hooks into ape core and ties everything together by looking for all local installed site-packages that start with `ape_`.
Then, it will loop through these potential `ape` plugins and see which ones have created a plugin type registration.
If the plugin type registration is found, then `ape` knows this package is a plugin and attempts to process it according to its registration interface.

```{warning}
Ensure your plugin's `__init__.py` file imports quickly by keeping all expensive imports in the hook functions locally.
This helps Ape register plugins faster, which is required when checking for API implementations.
```

### CLI Plugins

The `ape` CLI is built using the python package [click](https://palletsprojects.com/p/click/).
To create a CLI plugin, create any type of `click` command (such as a `click.group` or a `click.command`).

`_cli.py`:

```python
import click


@click.group
def cli():
    """My custom commands."""


@cli.command()
def my_sub_cmd():
    """My subcommand."""
```

Then, register it using `entrypoints`, which is a built-in python registry of items declared in `setup.py`.

`setup.py`:

```python
...
entry_points = (
    {
        "ape_cli_subcommands": [
            "ape_myplugin=ape_myplugin._cli:cli",
        ],
    },
)
...
```

If your project uses `pyproject.toml` instead of `setup.py`, declare the same entry-point in the `project.entry-points.ape_cli_subcommands` table:

`pyproject.toml`:

```toml
[project.entry-points.ape_cli_subcommands]
ape_myplugin = "ape_myplugin._cli:cli"
```

Ape names the command after the entry-point, without the `ape_` prefix and with underscores turned into dashes, so the entry-point above adds the command `ape myplugin`.

```{note}
Typically, a `_cli.py` module is used instead of a `__init__.py` module for the location of the Click CLI group because it is logically separate from the Python module loading process.
```

If you try to define them together and use `ape` as a library as well, there is a race condition in the loading process that will prevent the CLI plugin from working.

For common `click` usages, use the `ape.cli` namespace.
For example, use the [@existing_alias_argument() decorator](../methoddocs/cli.html#ape.cli.arguments.existing_alias_argument)) when you need a CLI argument for specifying an existing account alias:
Follow [this guide](./clis.html) to learn more about what you can do with the utilities found in `ape.cli`.

```python
import click
from ape.cli import existing_alias_argument


@click.command()
@existing_alias_argument()
def my_cmd(alias):
    click.echo(f"{alias} is an existing account!")
```

## Providers

A provider plugin connects Ape to a node or an RPC service.
For Ethereum-based networks, subclass `Web3Provider` from `ape_ethereum.provider`, which already implements most of `ProviderAPI` on top of `web3.py`.
Register the provider for each ecosystem and network it supports with the `ProviderPlugin` hook, as shown in [Registering API Classes](#registering-api-classes).

### Choosing a base class

```python
from ape.api import ProviderAPI, SubprocessProvider, UpstreamProvider
from ape_ethereum.provider import Web3Provider
```

- `ProviderAPI` (`ape.api.providers`) defines the interface every provider implements.
  Most of its methods are abstract, such as `connect`, `disconnect`, `chain_id`, `get_block`, `send_transaction` and `make_request`.
- `Web3Provider` (`ape_ethereum.provider`) implements `ProviderAPI` for Ethereum-based networks on top of `web3.py`.
  It handles blocks, transactions, receipts, logs, gas estimation, tracing and error decoding, so most Ethereum provider plugins subclass it and only supply the connection details.
- `UpstreamProvider` marks a provider that can also serve as the upstream node for forked networks.
  Hosted RPC services such as Infura and Alchemy mix it in: `class Infura(Web3Provider, UpstreamProvider)`.
- `SubprocessProvider` is for providers that start and manage a local node process, such as the development providers.

### Connection details

`Web3Provider` finds its endpoint from configuration, in this order: the `uri` (or `http_uri`, `ws_uri`, `ipc_path`) in the provider's settings, then the network-specific configuration, then a default.
A hosted service usually builds the URI itself from the network and an API key, and overrides these properties:

```python
class MyProvider(Web3Provider, UpstreamProvider):
    @property
    def uri(self) -> str:
        key = os.environ["MY_SERVICE_API_KEY"]
        ecosystem = self.network.ecosystem.name
        network = self.network.name
        return f"https://{ecosystem}-{network}.example.com/{key}"

    @property
    def http_uri(self) -> str:
        return self.uri

    @property
    def ws_uri(self) -> str | None:
        # Return None when this network has no websocket endpoint.
        return "wss" + self.uri[4:]
```

`ape-infura` and `ape-alchemy` both follow this pattern, including per-network host names and a list of networks that support websockets.

### Connecting and disconnecting

`Web3Provider.connect()` creates the `web3` instance from the URIs above, checks that it is reachable, verifies the chain ID against the network, and injects the proof-of-authority middleware when needed.
Override `connect()` only when you need something extra, such as a custom `requests` session for authentication, as `ape-infura` does:

```python
def connect(self):
    session = Session()
    if secret := os.environ.get("MY_SERVICE_API_SECRET"):
        session.auth = ("", secret)

    self._web3 = Web3(
        RetryingHTTPProvider(self.uri, session=session, retry_settings=self.retry_settings)
    )
    self._web3.eth.set_gas_price_strategy(rpc_gas_price_strategy)
```

When you replace `connect()` entirely, remember to set `self._web3`, and to apply any middleware your networks need.
`disconnect()` should release the connection by setting `self._web3 = None` and clearing any cached per-connection state, such as API keys or cached URIs.

Users connect with a context manager or explicitly:

```python
from ape import networks

with networks.ethereum.mainnet.use_provider("my_provider"):
    ...
```

### Registering networks

Register the provider once for every ecosystem and network it supports.
Keep the imports inside the hook so Ape can discover plugins quickly:

```python
from ape import plugins


@plugins.register(plugins.ProviderPlugin)
def providers():
    from ape_my_provider.provider import MyProvider
    from ape_my_provider.utils import NETWORKS

    for ecosystem_name, network_names in NETWORKS.items():
        for network_name in network_names:
            yield ecosystem_name, network_name, MyProvider
```

The ecosystem and network names must match the names Ape knows, which for EVM networks come from `evmchains`.
If your service uses different names in its host names, keep a mapping in the plugin, as `ape-infura` does with `INFURA_ECOSYSTEM_NAMES`.
A network that Ape does not know can be added by the user as a custom network in `ape-config.yaml`.

### Configuration

Register a `PluginConfig` subclass with the `Config` hook to give your plugin its own section in `ape-config.yaml`:

```python
@plugins.register(plugins.Config)
def config_class():
    from ape_my_provider.config import MyProviderConfig

    return MyProviderConfig
```

The section name is the plugin name, so `ape-my-provider` reads `my_provider:`.
Inside the provider, `self.config` is the loaded plugin config and `self.settings` also includes any `provider_settings` passed at runtime.
Environment variables named `APE_<PLUGIN>_<FIELD>` are read by `PluginConfig` automatically.

### Errors

`Web3Provider.make_request()` turns node errors into Ape exceptions, including decoded revert errors.
If your service returns errors differently, override `get_virtual_machine_error()` to translate them, as `ape-infura` and `ape-alchemy` do.

### Rate-limit retries

Ape retries requests that a node or RPC service rejects with HTTP `429` (rate-limited) or `503` (temporarily unavailable).
See [Rate Limits and Retries](networks.md#rate-limits-and-retries) for the user-facing settings.

To ship defaults that suit your service, declare a `retry: RetrySettings` field on your plugin's config class.
No other code is required: `Web3Provider` reads it from the provider's config, and users can still override individual values in their `ape-config.yaml` or with `provider_settings`.

```python
from ape.api import PluginConfig
from ape.utils import RetrySettings


class MyProviderConfig(PluginConfig):
    retry: RetrySettings = RetrySettings(max_retries=5, min_retry_delay=500)
```

If the defaults depend on other settings, such as a service plan, define a `get_retry_settings()` method on the config class instead.
It must return the `RetrySettings` to use, for example a preset chosen by another config field, with any explicitly configured `retry` values applied on top.

If your provider builds its own `web3.py` instance, for example to pass a custom `requests` session, use `ape_ethereum.retry.RetryingHTTPProvider` as its HTTP provider so direct `provider.web3.eth.*` calls and batch requests are retried the same way:

```python
from ape_ethereum.retry import RetryingHTTPProvider

self._web3 = Web3(RetryingHTTPProvider(uri, session=session, retry_settings=self.retry_settings))
```

To apply the same retry logic elsewhere, such as when opening a websocket connection, call `self.retry_settings.call(func)` or `ape.utils.request_with_retry()`.

## Using Plugins

Once you have finished implementing and registering your API classes, they will now be part of `ape`. For example,
if you implemented the `AccountAPI`, you can now use accounts created from this plugin. The top-level `ape` manager
classes are indifferent about the source of the plugin.

```python
from ape import accounts

# The manager can load accounts from any account-based plugin.
my_ledger_account = accounts.load("ledger_0")  # Created using the 'ape-ledger' plugin
my_trezor_account = accounts.load("trezor_0")  # Created using the 'ape-trezor' plugin
```

Similarly, if you implemented a `ProviderAPI`, that provider is now accessible in the CLI via the `--network` option:

```bash
ape console my_script --network ethereum:local:my_provider_plugin
```

```{note}
The `--network` option is available on the commands `test` and `console` as well as any CLI command that uses the [network option decorator](../methoddocs/cli.html?highlight=network_option#ape.cli.options.network_option).
```

To learn more about networks in Ape, follow [this guide](./networks.html).

When creating the CLI-based plugins, you should see your CLI command as a top-level command in the `ape --help` output:

```
Commands:
  ...
  my-plugin  Utilities for my plugin
  ...
```

To edit the description of the CLI command (or group), you can either set the `short_help` kwarg or use a doc-str on the command:

```python
import click


@click.command(short_help="Utilities for my plugin")
def cli():
    pass


""" Or """


@click.command()
def cli():
    """Utilities for my plugin"""
```

## Logging

Use Ape's logger in your plugin by importing it from the `ape.logging` module or by using it off the CLI context (from using the `@ape_cli_context` decorator).

### Import the logger from the logging module

```python
from ape.logging import logger

logger.info("This is a log message")
```

### Use the logger from the `@ape_cli_context`

```python
from ape.cli import ape_cli_context


@ape_cli_context()
def my_command(cli_ctx):
    cli_ctx.logger.info("my log message")
```
