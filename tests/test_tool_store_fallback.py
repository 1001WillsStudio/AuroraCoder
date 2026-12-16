import runpy
import sys
from pathlib import Path


def test_missing_optional_toolstore_returns_an_error_instead_of_raising(monkeypatch):
    monkeypatch.setitem(sys.modules, "toolstore", None)
    monkeypatch.setitem(sys.modules, "toolstore.native_tool", None)
    module = Path(__file__).resolve().parents[1] / "src/core_tools/tool_store_client.py"
    client = runpy.run_path(str(module))
    arguments = {"action": "search", "query": "sample"}
    message, returned = client["tool_store_tool"](arguments)
    assert message.startswith("Error:") and "ToolStore" in message
    assert returned == arguments
    assert client["get_primary_tool_schemas"]() == []


def test_open_panel_tolerates_an_uninstalled_toolstore(monkeypatch):
    from src.code_tools import tool_store_panel

    monkeypatch.setattr(tool_store_panel, "_raw_ts", None)
    panel = tool_store_panel.ToolStorePanel()
    assert panel.render({"previously-open"}) == ""
    monkeypatch.setattr(tool_store_panel, "_raw_ts", lambda **kwargs: "null")
    assert panel.render({"previously-open"}) == ""
