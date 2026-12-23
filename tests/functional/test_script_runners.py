import os
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from ape import plugins
from ape.api.scripts import ScriptRunnerAPI
from ape.plugins.pluggy_patch import plugin_manager as pluggy_manager
from ape_run._cli import ScriptCommand


class EchoScriptRunner(ScriptRunnerAPI):
    def get_command(self, script_path: Path, name: str) -> click.Command:
        @click.command(name=name, short_help=f"{script_path.relative_to(Path.cwd())}")
        def run():
            click.echo(f"ran {script_path.name}")

        return run


class EchoScriptRunnerPlugin:
    @plugins.register(plugins.ScriptRunnerPlugin)
    def register_script_runner(self):
        return (".s.sol",), EchoScriptRunner


@pytest.fixture
def echo_script_runner_plugin():
    plugin = EchoScriptRunnerPlugin()
    pluggy_manager.register(plugin, name="echo_scripts")
    yield plugin
    pluggy_manager.unregister(plugin)


@pytest.fixture
def project_with_foreign_scripts(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "hello.py").write_text("def main():\n    print('hello')\n")
    (tmp_path / "scripts" / "Seed.s.sol").write_text("// seed\n")
    (tmp_path / "script").mkdir()
    (tmp_path / "script" / "Deploy.s.sol").write_text("// deploy\n")
    (tmp_path / "script" / "helper.py").write_text("def main():\n    print('helper')\n")
    (tmp_path / "script" / "_Private.s.sol").write_text("// private\n")
    original_cwd = Path.cwd()
    os.chdir(tmp_path)
    yield tmp_path
    os.chdir(original_cwd)


def test_commands_runs_registered_script_runner_extensions(
    echo_script_runner_plugin, project_with_foreign_scripts
):
    script_command = ScriptCommand(name="run")

    commands = script_command.commands

    assert sorted(commands) == ["Deploy", "Seed", "hello"]
    result = CliRunner().invoke(commands["Deploy"])
    assert result.exit_code == 0, result.output
    assert result.output == "ran Deploy.s.sol\n"
    assert script_command.get_command(None, "script/Deploy.s.sol").name == "Deploy"
    assert script_command.get_command(None, "scripts/hello.py").name == "hello"


@pytest.fixture
def register_script_runner_plugin():
    script_plugins = []

    def register(extension, runner_class):
        class ScriptPlugin:
            @plugins.register(plugins.ScriptRunnerPlugin)
            def register_script_runner(self):
                return (extension,), runner_class

        plugin = ScriptPlugin()
        pluggy_manager.register(plugin, name=f"{extension}_{runner_class.__name__}")
        script_plugins.append(plugin)

    yield register

    for plugin in script_plugins:
        pluggy_manager.unregister(plugin)


class BrokenScriptRunner(ScriptRunnerAPI):
    def get_command(self, script_path: Path, name: str) -> click.Command:
        raise ValueError("cannot parse")


class UnloadableScriptRunner(EchoScriptRunner):
    def __init__(self):
        raise ValueError("cannot load")


@pytest.mark.parametrize("extensions", [(".sol", ".s.sol"), (".s.sol", ".sol")])
def test_commands_longest_extension_wins(
    register_script_runner_plugin, project_with_foreign_scripts, extensions
):
    runner_classes = {".sol": BrokenScriptRunner, ".s.sol": EchoScriptRunner}
    for extension in extensions:
        register_script_runner_plugin(extension, runner_classes[extension])

    assert sorted(ScriptCommand(name="run").commands) == ["Deploy", "Seed", "hello"]


@pytest.mark.parametrize("runner_class", [BrokenScriptRunner, UnloadableScriptRunner])
def test_commands_runner_raises(
    register_script_runner_plugin, project_with_foreign_scripts, runner_class
):
    register_script_runner_plugin(".s.sol", runner_class)
    assert sorted(ScriptCommand(name="run").commands) == ["hello"]


@pytest.mark.parametrize(
    "script,expected",
    [
        pytest.param("hello", "Run 'hello.py:main'", id="name"),
        pytest.param("scripts/hello.py", "Run 'hello.py:main'", id="python_path"),
        pytest.param("scripts/hello.s.sol", "scripts/hello.s.sol", id="same_folder_path"),
        pytest.param("script/hello.s.sol", "script/hello.s.sol", id="other_folder_path"),
        pytest.param("script/nested/hello.s.sol", "script/nested/hello.s.sol", id="nested_path"),
    ],
)
def test_get_command_scripts_share_name(
    echo_script_runner_plugin, project_with_foreign_scripts, script, expected
):
    for folder in ("scripts", "script", "script/nested"):
        (project_with_foreign_scripts / folder).mkdir(exist_ok=True)
        (project_with_foreign_scripts / folder / "hello.s.sol").write_text("// hello\n")

    command = ScriptCommand(name="run").get_command(None, script)
    assert command.name == "hello"
    assert command.short_help == expected


def test_commands_folder_without_scripts(echo_script_runner_plugin, project_with_foreign_scripts):
    helpers_folder = project_with_foreign_scripts / "script" / "helpers"
    helpers_folder.mkdir()
    (helpers_folder / "Base.sol").write_text("// base\n")
    assert "helpers" not in ScriptCommand(name="run").commands


def test_commands_only_python_scripts_skips_plugins(tmp_path, monkeypatch):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "hello.py").write_text("def main():\n    print('hello')\n")
    monkeypatch.chdir(tmp_path)
    script_command = ScriptCommand(name="run")
    assert sorted(script_command.commands) == ["hello"]
    assert script_command.get_command(None, "scripts/hello.py").name == "hello"
    assert "script_runners" not in vars(script_command)
