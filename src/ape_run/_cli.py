import inspect
import os
import sys
import traceback
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from runpy import run_module
from typing import TYPE_CHECKING, Any

import click

from ape.cli.commands import ConnectedProviderCommand
from ape.cli.options import _VERBOSITY_VALUES, _create_verbosity_kwargs, verbosity_option
from ape.exceptions import ApeException, handle_ape_exception
from ape.logging import logger

if TYPE_CHECKING:
    from ape.api.scripts import ScriptRunnerAPI

PYTHON_SCRIPTS_FOLDER_NAME = "scripts"


@contextmanager
def use_scripts_sys_path(path: Path):
    # perf: avoid importing at top of module so `--help` is faster.
    from ape.utils.os import use_temp_sys_path

    # First, ensure there is not an existing scripts module.
    scripts = sys.modules.get("scripts")
    if scripts:
        del sys.modules["scripts"]

        # Sometimes, an installed module is somehow missing a __file__
        # and mistaken by Python to be a system module. We can handle
        # that by also checking some internal properties for the right path.
        excl_paths = (
            [Path(scripts.__file__).parent]
            if scripts.__file__
            else [
                Path(p).parent
                for p in getattr(getattr(scripts, "__path__", None), "_path", []) or []
            ]
        )

    else:
        excl_paths = None

    with use_temp_sys_path(path, exclude=excl_paths):
        yield

    if scripts and sys.modules.get("scripts") != scripts:
        sys.modules["scripts"] = scripts


def get_module(script_path: Path) -> str:
    mod_name = ".".join(
        str(script_path).replace(os.path.sep, ".").split("scripts.")[-1].split(".")[:-1]
    )
    return mod_name if "." in mod_name else f"scripts.{mod_name}"


def run_script_module(script_path: Path):
    mod_name = get_module(script_path)
    return run_module(mod_name)


class ScriptCommand(click.MultiCommand):
    def __init__(self, *args, **kwargs):
        if "result_callback" not in kwargs:
            kwargs["result_callback"] = self.result_callback

        super().__init__(*args, **kwargs)
        self._namespace = {}
        self._command_called = None
        self._has_warned_missing_hook: set[Path] = set()

    def invoke(self, ctx: click.Context) -> Any:
        from ape.utils.basemodel import ManagerAccessMixin as access

        try:
            return super().invoke(ctx)
        except Exception as err:
            if ctx.params["interactive"]:
                # Print the exception trace and then launch the console
                # Attempt to use source-traceback style printing.
                network_value = (
                    ctx.params.get("network") or access.network_manager.default_ecosystem.name
                )
                with access.network_manager.parse_network_choice(
                    network_value, disconnect_on_exit=False
                ):
                    path = ctx.obj.local_project.path
                    assert isinstance(path, Path)  # For mypy.
                    if not isinstance(err, ApeException) or not handle_ape_exception(err, (path,)):
                        err_info = traceback.format_exc()
                        click.echo(err_info)

                    self._launch_console()
            else:
                # Don't handle error - raise exception as normal.
                raise

    def _get_command(self, filepath: Path) -> click.Command | click.Group | None:
        scripts_folder = Path.cwd() / "scripts"
        relative_filepath = filepath.relative_to(scripts_folder)

        # First load the code module by compiling it
        # NOTE: This does not execute the module
        logger.debug(f"Parsing module: {relative_filepath}")
        try:
            code = compile(filepath.read_text(encoding="utf8"), filepath, "exec")
        except SyntaxError as e:
            logger.error_from_exception(e, f"Exception while parsing script: {relative_filepath}")
            return None  # Prevents stalling scripts

        # NOTE: Introspect code structure only for given patterns (do not execute it to find hooks)
        if "cli" in code.co_names:
            # If the module contains a click cli subcommand, process it and return the subcommand
            logger.debug(f"Found 'cli' command in script: {relative_filepath}")

            with use_scripts_sys_path(filepath.parent.parent):
                try:
                    cli_ns = run_script_module(filepath)
                except Exception as e:  # noqa: BLE001
                    logger.error_from_exception(
                        e, f"Exception while parsing script: {relative_filepath}"
                    )
                    return None  # Prevents stalling scripts

            self._namespace[filepath.stem] = cli_ns
            cli_obj = cli_ns["cli"]
            if not isinstance(cli_obj, click.Command):
                logger.warning("Found `cli()` method but it is not a click command.")
                return None

            params = [getattr(x, "name", None) for x in cli_obj.params]
            if "verbosity" not in params:
                option_kwargs = _create_verbosity_kwargs()
                option = click.Option(_VERBOSITY_VALUES, **option_kwargs)
                cli_obj.params.append(option)

            cli_obj.name = filepath.stem if cli_obj.name in ("cli", "", None) else cli_obj.name
            return cli_obj

        elif "main" in code.co_names:
            logger.debug(f"Found 'main' method in script: {relative_filepath}")

            @click.command(
                cls=ConnectedProviderCommand,
                short_help=f"Run '{relative_filepath}:main'",
                name=relative_filepath.stem,
            )
            @verbosity_option()
            def call(network):
                _ = network  # Downstream might use this
                with use_scripts_sys_path(filepath.parent.parent):
                    main_ns = run_script_module(filepath)

                main_ns["main"]()  # Execute the script
                self._namespace[filepath.stem] = main_ns

            return call

        else:
            if relative_filepath not in self._has_warned_missing_hook:
                # Not a script solely to be run by Ape; ignore.
                logger.debug(f"No 'main' method or 'cli' command in script: {relative_filepath}")
                self._has_warned_missing_hook.add(relative_filepath)

            @click.command(
                cls=ConnectedProviderCommand,
                short_help=f"Run '{relative_filepath}:main'",
                name=relative_filepath.stem,
            )
            def call():
                with use_scripts_sys_path(filepath.parent.parent):
                    empty_ns = run_script_module(filepath)

                # Nothing to call, everything executes on loading
                self._namespace[filepath.stem] = empty_ns

            return call

    @cached_property
    def script_runners(self) -> dict[str, "ScriptRunnerAPI"]:
        """
        Each plugin-registered script extension mapped to the runner for it.
        """
        from ape.utils.basemodel import ManagerAccessMixin as access

        script_runners: dict[str, ScriptRunnerAPI] = {}
        for plugin_name, (
            extensions,
            runner_class,
        ) in access.plugin_manager.register_script_runner:
            try:
                runner = runner_class()
            except Exception as err:  # noqa: BLE001
                logger.error_from_exception(
                    err, f"Failed to load the script runner from plugin '{plugin_name}'"
                )
                continue

            for extension in extensions:
                if extension in script_runners:
                    logger.warning(
                        f"Ignoring '{extension}' scripts from plugin '{plugin_name}': "
                        "another plugin already runs them."
                    )
                    continue

                script_runners[extension] = runner

        return script_runners

    @property
    def commands(self) -> dict[str, click.Command | click.Group]:
        # perf: Don't reference `.local_project.scripts_folder` here;
        #   it's too slow when doing just doing `--help`.
        commands: dict[str, click.Command | click.Group] = {}
        for folder_name in self._get_scripts_folder_names():
            scripts_folder = Path.cwd() / folder_name
            if scripts_folder.is_dir():
                runs_python = folder_name == PYTHON_SCRIPTS_FOLDER_NAME
                commands = {**self._get_cli_commands(scripts_folder, runs_python), **commands}

        return commands

    def _get_scripts_folder_names(self) -> list[str]:
        runner_folder_names = {
            runner.scripts_folder_name for runner in self.script_runners.values()
        }
        return [
            PYTHON_SCRIPTS_FOLDER_NAME,
            *sorted(runner_folder_names - {PYTHON_SCRIPTS_FOLDER_NAME}),
        ]

    def _get_cli_commands(self, base_path: Path, runs_python: bool = True) -> dict:
        commands: dict[str, click.Command] = {}

        # Python scripts come last, to win over a foreign script of the same name.
        for filepath in sorted(base_path.iterdir(), key=lambda path: (path.suffix == ".py", path)):
            if filepath.stem.startswith("_"):
                continue  # Ignore any "private" files

            elif filepath.is_dir():
                group = click.Group(
                    name=filepath.stem, short_help=f"Run a script from '{filepath.stem}'"
                )
                subcommands = self._get_cli_commands(filepath, runs_python)
                if not subcommands and not runs_python:
                    continue

                for subcommand in subcommands.values():
                    group.add_command(subcommand)

                commands[filepath.stem] = group

            if filepath.suffix == ".py" and runs_python:
                cmd = self._get_command(filepath)
                if cmd:  # NOTE: Don't allow calling commands that failed to load
                    commands[filepath.stem] = cmd

            elif runner_command := self._get_runner_command(filepath):
                name, cmd = runner_command
                commands[name] = cmd

        return commands

    def _get_runner_command(self, filepath: Path) -> tuple[str, click.Command] | None:
        if not filepath.is_file() or not (script_runner := self._find_script_runner(filepath)):
            return None

        name, runner = script_runner
        try:
            cmd = runner.get_command(filepath, name)
        except Exception as err:  # noqa: BLE001
            logger.error_from_exception(err, f"Exception while parsing script: {filepath.name}")
            return None  # Prevents stalling scripts

        return (name, cmd) if cmd else None

    def _find_script_runner(self, filepath: Path) -> tuple[str, "ScriptRunnerAPI"] | None:
        extensions = [ext for ext in self.script_runners if filepath.name.endswith(ext)]
        if not extensions:
            return None

        extension = max(extensions, key=len)
        return filepath.name.removesuffix(extension), self.script_runners[extension]

    def list_commands(self, ctx):
        return sorted(self.commands)

    def get_command(self, ctx, name):
        script_path = Path(name)
        if script_path.exists():
            name, _ = self._find_script_runner(script_path) or (script_path.stem, None)

        if name in self.commands:
            self._command_called = name
            return self.commands[name]

        # NOTE: don't return anything so Click displays proper error

    def result_callback(self, result, interactive: bool):  # type: ignore[override]
        if interactive:
            return self._launch_console()

        return result

    def _launch_console(self):
        from ape.utils.basemodel import ManagerAccessMixin as access

        trace = inspect.trace()
        trace_frames = [
            x for x in trace if x.filename.startswith(str(access.local_project.scripts_folder))
        ]
        if not trace_frames:
            # Error from Ape internals; avoid launching console.
            sys.exit(1)

        # Use most recently matching frame.
        frame = trace_frames[-1].frame

        try:
            globals_dict = {k: v for k, v in frame.f_globals.items() if not k.startswith("__")}
            extra_locals = {
                **self._namespace.get(self._command_called, {}),
                **globals_dict,
                **frame.f_locals,
            }

        finally:
            # Avoid keeping a reference to a frame to avoid reference cycles.
            if frame:
                del frame

        from ape_console._cli import console

        return console(project=access.local_project, extra_locals=extra_locals, embed=True)


@click.command(
    cls=ScriptCommand,
    short_help="Run scripts from the `scripts/` folder",
)
@click.option(
    "-I",
    "--interactive",
    is_flag=True,
    default=False,
    help="Drop into interactive console session after running",
)
def cli(interactive):
    """
    Run scripts from the "scripts/" folder of a project. A script must either define a ``main()``
    method, or define a command named ``cli`` that is a ``click.Command`` or ``click.Group`` object.
    Scripts with only a ``main()`` method will be called with a network option given to the command.
    Scripts with a ``cli`` command should import any mix-ins necessary to operate from the
    ``ape.cli`` package.
    """
    _ = interactive  # NOTE: Used in above callback handler
