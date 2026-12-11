"""Check the explicit unit budget and distinguish rate limiting from retry policy."""
from configparser import ConfigParser
from pathlib import Path
import unittest

UNITS = Path(__file__).resolve().parents[1]


def load_unit(role):
    parser = ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    with (UNITS/f'hermes-mtls-metrics-{role}.service').open() as stream:
        parser.read_file(stream)
    return parser


class UnitBudgets(unittest.TestCase):
    def test_publisher_budget_leaves_start_headroom_for_30s_timer(self):
        u = load_unit('publish')
        for key, value in {'CPUQuota': '20%', 'MemoryMax': '64M', 'MemorySwapMax': '0',
                           'TasksMax': '8', 'Restart': 'no', 'TimeoutStartSec': '10s'}.items():
            with self.subTest(key=key):
                self.assertEqual(u['Service'].get(key), value)
        self.assertEqual(u['Unit'].get('StartLimitIntervalSec'), '60s')
        self.assertEqual(u['Unit'].get('StartLimitBurst'), '4')

    def test_exporter_has_bounded_restart_rate_and_resources(self):
        u = load_unit('exporter')
        for key, value in {'CPUQuota': '25%', 'MemoryMax': '128M', 'MemorySwapMax': '0',
                           'TasksMax': '32', 'Restart': 'on-failure', 'RestartSec': '5s'}.items():
            with self.subTest(key=key):
                self.assertEqual(u['Service'].get(key), value)
        self.assertEqual(u['Unit'].get('StartLimitIntervalSec'), '60s')
        self.assertEqual(u['Unit'].get('StartLimitBurst'), '3')


if __name__ == '__main__':
    unittest.main()
