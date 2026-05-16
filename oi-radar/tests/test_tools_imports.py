import importlib


def test_research_reporting_tools_import():
    assert importlib.import_module("tools.review_report")
    assert importlib.import_module("tools.compare_runs")
