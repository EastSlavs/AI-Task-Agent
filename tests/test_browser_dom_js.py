"""Execute the fixed DOM readers against a minimal simulated DOM using Node.

Node is optional; this checks JavaScript syntax, privacy filtering and limits
in development. The Windows live smoke test checks real browser semantics.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from ops_agent import browser_dom


@unittest.skipUnless(shutil.which("node"),"Optional Node.js DOM reader checks")
class DOMReaderTests(unittest.TestCase):
    def run_fixture(self,case):
        scripts={key:getattr(browser_dom,key) for key in (
            "PAGE_SNAPSHOT_JS","ELEMENT_SNAPSHOT_JS","ELEMENT_META_JS",
            "PAGE_SCROLL_JS","ELEMENT_SCROLL_JS")}
        payload=json.dumps({"scripts":scripts,"case":case},ensure_ascii=False)
        fixture=Path(__file__).with_name("browser_dom_fixture.js")
        result=subprocess.run(["node",str(fixture)],input=payload,encoding="utf-8",
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=20)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)

    def test_visible_snapshot_excludes_hidden_offscreen_and_input_text(self):
        result=self.run_fixture("visible")
        serialized=json.dumps(result,ensure_ascii=False)
        self.assertIn("Visible paragraph",serialized)
        self.assertIn("Normal search",serialized)
        self.assertIn("敏感输入框",serialized)
        for private in ("INPUT_VALUE","PASSWORD_VALUE","EDITABLE_VALUE","HIDDEN_TEXT","OFFSCREEN_TEXT"):
            self.assertNotIn(private,serialized)
        self.assertEqual(len(result["items"]),4)

    def test_page_scope_pagination_and_search(self):
        result=self.run_fixture("page")
        self.assertIn("OFFSCREEN_TEXT",result["text"])
        self.assertTrue(result["more_text"])
        self.assertEqual(result["next_offset"],100)
        second=self.run_fixture("next")
        self.assertGreater(second["next_offset"],100)
        query=self.run_fixture("query")
        self.assertEqual(query["text"],"OFFSCREEN_TEXT\n")

    def test_element_metadata_and_scroll_scripts(self):
        result=self.run_fixture("meta")
        self.assertTrue(result["password"]["sensitive"])
        self.assertTrue(result["normal"]["editable"])
        self.assertTrue(result["submit"]["submit"])
        self.assertEqual(result["scroll"],[0,900])
