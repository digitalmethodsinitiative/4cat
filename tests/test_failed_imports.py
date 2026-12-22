import importlib
from pathlib import Path

import pytest

from common.lib.module_loader import ModuleCollector


"""
What 4CAT reports when a module cannot be loaded.

A package that is not installed can be fixed by installing 4CAT's dependencies, so the warning says how. Other
errors cannot, so the warning gives the error itself.
"""


@pytest.fixture
def make_collector():
    def make(using_docker=False):
        # without __init__, which would load all modules
        collector = ModuleCollector.__new__(ModuleCollector)
        collector.config = {"PATH_ROOT": Path(__file__).parent.parent, "USING_DOCKER": using_docker}
        collector.missing_modules = {}
        collector.failed_modules = {}
        return collector
    return make


def import_error(module_name):
    with pytest.raises((ImportError, SyntaxError)) as error:
        importlib.import_module(module_name)
    return error.value


def test_nothing_to_report(make_collector):
    assert make_collector().get_failed_import_warning() == ""


def test_missing_package(make_collector):
    collector = make_collector()
    error = import_error("package_that_is_not_installed")
    for module in ("processors.one", "processors.two", "processors.two"):
        collector.add_failed_import(module, error)

    assert collector.missing_modules == {"package_that_is_not_installed": {"processors.one", "processors.two"}}
    assert not collector.failed_modules
    warning = collector.get_failed_import_warning()
    assert "(needed by processors.one, processors.two)" in warning
    assert "migrate.py --no-migrate" in warning


@pytest.mark.parametrize("using_docker", [True, False])
def test_docker_needs_both_containers(make_collector, using_docker):
    collector = make_collector(using_docker)
    collector.add_failed_import("processors.one", import_error("package_that_is_not_installed"))
    assert ("--component frontend" in collector.get_failed_import_warning()) is using_docker


def test_missing_4cat_file(make_collector):
    """installing packages does not bring back one of 4CAT's own files"""
    collector = make_collector()
    collector.add_failed_import("processors.one", import_error("common.lib.file_that_does_not_exist"))

    assert not collector.missing_modules
    warning = collector.get_failed_import_warning()
    assert "file_that_does_not_exist" in warning
    assert "migrate.py" not in warning


def test_syntax_error(make_collector, tmp_path, monkeypatch):
    tmp_path.joinpath("module_with_mistake.py").write_text("x = 1\ndef broken(:\n")
    monkeypatch.syspath_prepend(tmp_path)
    collector = make_collector()
    collector.add_failed_import("module_with_mistake", import_error("module_with_mistake"))

    assert not collector.missing_modules
    warning = collector.get_failed_import_warning()
    assert "SyntaxError" in warning and "line 2" in warning
    assert "migrate.py" not in warning
