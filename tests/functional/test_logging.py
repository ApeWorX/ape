import click
import pytest
from click.testing import CliRunner

from ape.cli import ape_cli_context
from ape.logging import LogLevel, logger, sanitize_url, silenced


@pytest.fixture
def simple_runner():
    return CliRunner()


@click.group()
def group_for_testing():
    pass


def test_info(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        with cli_ctx.logger.at_level(LogLevel.INFO):
            cli_ctx.logger.info("this is a test")

    result = simple_runner.invoke(group_for_testing, "cmd")
    assert "INFO" in result.output
    assert "this is a test" in result.output


def test_info_level_higher(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        cli_ctx.logger.info("this is a test")

    logger._did_parse_sys_argv = False
    result = simple_runner.invoke(group_for_testing, ("cmd", "-v", "WARNING"))

    # You don't get INFO log when log level is higher
    assert "INFO" not in result.output
    assert "this is a test" not in result.output


def test_warning(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        with cli_ctx.logger.at_level(LogLevel.WARNING):
            cli_ctx.logger.warning("this is a test")

    result = simple_runner.invoke(group_for_testing, "cmd")
    assert "WARNING" in result.output
    assert "this is a test" in result.output


def test_diagnostics_go_to_stderr():
    @click.command()
    def cmd():
        with logger.at_level(LogLevel.INFO):
            logger.info("result")
            logger.warning("a warning")
            logger.error("an error")

    result = CliRunner(mix_stderr=False).invoke(cmd)
    assert result.exit_code == 0
    assert "result" in result.stdout
    assert "a warning" not in result.stdout
    assert "an error" not in result.stdout
    assert "a warning" in result.stderr
    assert "an error" in result.stderr
    assert "result" not in result.stderr


def test_warning_level_higher(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        with cli_ctx.logger.at_level(LogLevel.WARNING.value + 1):
            cli_ctx.logger.warning("this is a test")

    logger._did_parse_sys_argv = False
    result = simple_runner.invoke(group_for_testing, ("cmd", "-v", "ERROR"))
    assert "WARNING" not in result.output
    assert "this is a test" not in result.output


def test_success(simple_runner):
    # Since the log level defaults to INFO,
    # this test also ensures that we get SUCCESS logs
    # without having to specify verbosity
    @group_for_testing.command()
    @ape_cli_context(default_log_level=LogLevel.INFO.value)
    def cmd(cli_ctx):
        with cli_ctx.logger.at_level(LogLevel.SUCCESS):
            cli_ctx.logger.success("this is a test")

    logger._did_parse_sys_argv = False
    result = simple_runner.invoke(group_for_testing, "cmd")
    assert "SUCCESS" in result.output
    assert "this is a test" in result.output


def test_success_level_higher(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        with cli_ctx.logger.at_level(LogLevel.SUCCESS.value + 1):
            cli_ctx.logger.success("this is a test")

    logger._did_parse_sys_argv = False
    result = simple_runner.invoke(group_for_testing, ("cmd", "-v", "WARNING"))
    assert "SUCCESS" not in result.output
    assert "this is a test" not in result.output


def test_format(simple_runner):
    @group_for_testing.command()
    @ape_cli_context()
    def cmd(cli_ctx):
        cli_ctx.logger.format(fmt="%(message)s")
        try:
            with cli_ctx.logger.at_level(LogLevel.SUCCESS):
                cli_ctx.logger.success("this is a test")
        finally:
            cli_ctx.logger.format()

    logger._did_parse_sys_argv = False
    result = simple_runner.invoke(group_for_testing, ("cmd", "-v", "SUCCESS"))
    assert "SUCCESS" not in result.output


@pytest.mark.parametrize(
    "level", (LogLevel.INFO, LogLevel.INFO.value, LogLevel.INFO.name, "LogLevel.INFO")
)
def test_set_level(level):
    logger.set_level(level)
    assert logger.level == LogLevel.INFO.value


def test_at_level():
    level_to_set = next(lvl for lvl in LogLevel if lvl != logger.level)
    initial_level = logger.level
    with logger.at_level(level_to_set):
        assert logger.level == level_to_set

    assert logger.level == initial_level


@pytest.mark.parametrize("mode", ("at_level", "disabled", "silenced"))
def test_log_level_after_exception(mode, ape_caplog):
    initial_level = logger.level
    error = ValueError("command failed")

    def fail():
        raise error

    try:
        with logger.at_level(LogLevel.WARNING):
            with pytest.raises(ValueError) as caught:
                if mode == "at_level":
                    with logger.at_level(LogLevel.DEBUG):
                        fail()
                elif mode == "disabled":
                    with logger.disabled():
                        fail()
                else:
                    silenced(fail)()

            assert caught.value is error
            assert logger.level == LogLevel.WARNING
            logger.error("Logging after the failed command")
            assert "Logging after the failed command" in ape_caplog.head

        assert logger.level == initial_level
    finally:
        logger.set_level(initial_level)


@pytest.mark.parametrize(
    "url", ("https://user:password@example.com/v1/API_KEY", "https://example.com/v1/API_KEY")
)
def test_sanitize_url(url):
    actual = sanitize_url(url)
    expected = "https://example.com/[hidden]"
    assert actual == expected


def test_disabled(ape_caplog):
    message = "Can you hear me now?"
    with logger.disabled():
        logger.error(message)
        assert message not in ape_caplog.head

    # Show it is back.
    logger.error(message)
    assert message in ape_caplog.head


def test_silenced(ape_caplog):
    @silenced
    def method_to_silence(x: int, y: str):
        logger.error(f"{x} {y}")

    magic = [156236, "Asd#g"]
    unexpected = f"{magic[0]} {magic[1]}"
    method_to_silence(*magic)
    assert unexpected not in ape_caplog.head
