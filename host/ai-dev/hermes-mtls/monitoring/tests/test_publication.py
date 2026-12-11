import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

CANDIDATE = Path(__file__).resolve().parents[1]
REPO = CANDIDATE.parents[3]
IDENTITIES = {
    ('PrometheusRule', 'hermes-mtls-guest'),
    ('PrometheusRule', 'hermes-mtls-issuance-and-delivery'),
    ('ScrapeConfig', 'hermes-mtls-guest'),
    ('ServiceMonitor', 'hermes-cert-manager-expiry'),
}


def identities(paths):
    return {
        (doc['kind'], doc['metadata']['name'])
        for path in paths for doc in yaml.safe_load_all(path.read_text())
        if doc and doc.get('apiVersion', '').startswith('monitoring.coreos.com/')
    }


class PublicationTest(unittest.TestCase):
    def test_published_tree_contains_no_candidate_in_autosynced_monitoring(self):
        app = yaml.safe_load((REPO/'apps/monitoring-resources.yaml').read_text())
        self.assertEqual(app['spec']['source']['targetRevision'], 'HEAD')
        self.assertIn('automated', app['spec']['syncPolicy'])
        synced = REPO/app['spec']['source']['path']
        self.assertEqual(identities(synced.rglob('*.yaml')) & IDENTITIES, set(),
                         'publishing this tree would expose candidate manifests to Argo CD')
        self.assertEqual(identities(CANDIDATE.glob('*.yaml')), IDENTITIES)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    def validate(self, root):
        return subprocess.run([sys.executable, '-B', str(root/'scripts/validate_manifests.py')],
                              env={**os.environ, 'RUNNER_TEMP': str(self.tmp/'artifacts')},
                              capture_output=True, text=True, timeout=10)

    def snapshot(self):
        root = self.tmp/'repo'
        for folder in ('apps', 'bootstrap', 'infrastructure', 'scripts', str(CANDIDATE.relative_to(REPO))):
            shutil.copytree(REPO/folder, root/folder, ignore=shutil.ignore_patterns('__pycache__'))
        return root

    def test_ci_validator_accepts_the_candidate_as_published(self):
        run = self.validate(REPO)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn('PASS: Hermes monitoring candidate is outside declared Argo CD sources', run.stdout)

    def test_ci_rejects_a_copy_by_identity_even_under_a_different_filename(self):
        root = self.snapshot()
        target = root/'infrastructure/monitoring/renamed.yaml'
        shutil.copyfile(CANDIDATE/'cert-manager-monitor.yaml', target)
        run = self.validate(root)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('candidate-only monitoring resource', run.stderr)
        self.assertIn('renamed.yaml', run.stderr)

    def test_ci_rejects_argo_source_retargeted_to_a_candidate_parent(self):
        root = self.snapshot()
        appfile = root/'apps/monitoring-resources.yaml'
        app = yaml.safe_load(appfile.read_text())
        app['spec']['source']['path'] = str(CANDIDATE.parent.relative_to(REPO))
        app['spec']['source']['directory'] = {'recurse': True}
        appfile.write_text(yaml.safe_dump(app))
        run = self.validate(root)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('overlaps the Hermes monitoring candidate', run.stderr)

    def test_ci_rejects_multi_source_reference_to_candidate(self):
        root = self.snapshot()
        appfile = root/'apps/monitoring-resources.yaml'
        app = yaml.safe_load(appfile.read_text())
        active = app['spec'].pop('source')
        app['spec']['sources'] = [active, active | {'path': str(CANDIDATE.relative_to(REPO))}]
        appfile.write_text(yaml.safe_dump(app))
        run = self.validate(root)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn('overlaps the Hermes monitoring candidate', run.stderr)


if __name__ == '__main__':
    unittest.main()
