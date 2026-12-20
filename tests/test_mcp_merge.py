import asyncio
import unittest
from types import SimpleNamespace as NS

from backend.mcp_manager import Group, Manager


def tool(name, desc="d"):
    return NS(name=name, description=desc, inputSchema={"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]})


def conn(name, tools):
    return NS(cfg={"name": name}, tools=tools, status="connected")


class McpMergeTest(unittest.TestCase):
    def test_identical_servers_share_one_set_of_tools(self):
        m = Manager()
        same = lambda: [tool("search"), tool("read")]
        m.conns = {1: conn("panel-alpha", same()), 2: conn("panel-beta", same()), 3: conn("trello", [tool("cards")])}
        specs, mapping = m.tool_specs()
        names = sorted(s["function"]["name"] for s in specs)
        self.assertEqual(names, ["panel__read", "panel__search", "trello__cards"])
        params = next(s for s in specs if s["function"]["name"] == "panel__search")["function"]["parameters"]
        self.assertEqual(params["properties"]["server"]["enum"], ["panel-alpha", "panel-beta"])
        self.assertEqual(params["required"], ["server", "q"])

        c, t, args = m.route(mapping["panel__search"], {"server": "panel-beta", "q": "x"})
        self.assertIs(c, m.conns[2]); self.assertEqual((t, args), ("search", {"q": "x"}))
        c, _, err = m.route(mapping["panel__search"], {"q": "x"})
        self.assertIsNone(c); self.assertIn("panel-alpha", err)
        c, t, args = m.route(mapping["trello__cards"], {"q": "y"})
        self.assertIs(c, m.conns[3]); self.assertEqual(args, {"q": "y"})

    def test_different_tools_stay_separate(self):
        m = Manager()
        m.conns = {1: conn("a", [tool("x", "one")]), 2: conn("b", [tool("x", "two")])}
        specs, mapping = m.tool_specs()
        self.assertEqual(sorted(s["function"]["name"] for s in specs), ["a__x", "b__x"])
        self.assertFalse(any(isinstance(v[0], Group) for v in mapping.values()))
