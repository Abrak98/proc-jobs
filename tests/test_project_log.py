"""The engine's diagnostic log: one file per module and one common file, under the registry home."""

from __future__ import annotations

import logging

import pytest

from proc_lib import commands, core, project_log

from .conftest import ns, start, wait_terminal


@pytest.fixture(autouse=True)
def fresh_logger():
    def drop():
        logger = logging.Logger.manager.loggerDict.pop("project.commands", None)
        for handler in getattr(logger, "handlers", []):
            handler.close()

    drop()
    yield
    drop()


def test_start_and_kill_are_logged_per_module_and_commonly():
    assert start("logged", "sleep", "30") == 0
    assert commands.cmd_kill(ns(name="logged", force=True)) == 0
    wait_terminal("logged")

    logs = core.BASE / "logs"
    for name in ("commands", project_log.COMMON_LOG):
        text = (logs / f"{name}.log").read_text()
        assert "started logged pid=" in text
        assert "kill logged: signaled" in text


def test_asking_twice_adds_no_second_handler(tmp_path):
    project_log.configure(tmp_path / "own")
    first = project_log.get_logger("commands")
    again = project_log.get_logger("commands")
    assert first is again
    assert len(first.handlers) == 2
    first.info("one line")
    for name in ("commands", project_log.COMMON_LOG):
        assert (tmp_path / "own" / f"{name}.log").read_text().count("one line") == 1
