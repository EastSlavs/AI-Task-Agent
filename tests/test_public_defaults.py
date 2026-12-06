"""Public distribution must not assume any particular deployment."""
import ipaddress
import json
from pathlib import Path
import unittest

from ops_agent.app import DEFAULT_SETTINGS
from ops_agent.relay import DEFAULT_URL, make_model_client
from ops_agent.inventory import load_inventory


class PublicDefaultsTests(unittest.TestCase):
    def test_first_launch_requires_explicit_model_configuration(self):
        self.assertEqual(DEFAULT_URL, "")
        for field in ("relay_url","api_key","model_id","inventory_path","last_task_id",
                      "android_project","android_sdk","android_jdk","android_gradle","android_gradle_home"):
            self.assertEqual(DEFAULT_SETTINGS[field],"",field)
        self.assertFalse(DEFAULT_SETTINGS["api_use_proxy"])
        self.assertTrue(DEFAULT_SETTINGS["auto_readonly"])
        self.assertNotIn("auto_all",DEFAULT_SETTINGS)
        self.assertEqual(DEFAULT_SETTINGS["api_mode"],"openai")
        with self.assertRaisesRegex(ValueError,"Base URL"):
            make_model_client("openai",DEFAULT_URL,"",10)

    def test_example_inventory_contains_only_documentation_addresses(self):
        path=Path(__file__).resolve().parents[1]/"servers.example.json"
        servers=load_inventory(path)
        documentation_network=ipaddress.ip_network("192.0.2.0/24")
        self.assertGreaterEqual(len(servers),2)
        for server in servers.values():
            self.assertIn(ipaddress.ip_address(server.host),documentation_network)
            self.assertNotIn(server.username.lower(),("root","administrator"))
            self.assertIn(server.password,("", "REPLACE_LOCALLY"))
            self.assertEqual(server.passphrase,"")
