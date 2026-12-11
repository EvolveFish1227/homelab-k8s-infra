"""Render CR rule specs and run scenario assertions with the real promtool."""
import argparse
from pathlib import Path
import subprocess
import tempfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
GUEST = '{job="hermes-mtls-guest",instance="ai-dev"}'
CERT = 'certmanager_certificate_expiration_timestamp_seconds'
JOB = '{namespace="hermes-webapp",cronjob="hermes-server-leaf-delivery"}'
SCHEDULE = 'kube_cronjob_status_last_successful_time' + JOB
SUSPEND = 'kube_cronjob_spec_suspend' + JOB
FAILED_JOB = {
    'kube_job_status_start_time{namespace="hermes-webapp",job_name="delivery-fixture"}': '900',
    'kube_job_failed{namespace="hermes-webapp",job_name="delivery-fixture",condition="true"}': '1',
    'kube_job_owner{namespace="hermes-webapp",job_name="delivery-fixture",owner_kind="CronJob",owner_name="hermes-server-leaf-delivery",owner_is_controller="true"}': '1',
}
PREFIX = 'hermes_mtls_guest_'
BASE = {
    'up'+GUEST: '1', 'node_textfile_scrape_error'+GUEST: '0',
    'check_timestamp_seconds': '0+30x50', 'installed': '1',
    'installed_not_after_seconds': '1000000', 'served_verified': '1',
    'transaction_pending': '0', 'renewal_ok': '1', 'client_ca_not_after_seconds': '10000000',
    SCHEDULE: '0+30x50', SUSPEND: '0',
}
NAMES = ('hermes-backend-server', 'hermes-traefik-client', 'hermes-client-ca', 'hermes-webapp-tls')


def cert(name, labels='namespace="hermes-webapp"'):
    return f'{CERT}{{{labels},name="{name}"}}'


def scenario(name, updates, alerts=(), absent=(), foreign=(), *, minimum=None, quality=None):
    inputs = BASE | {cert(n): '10000000' for n in NAMES} | updates
    for key in absent:
        inputs.pop(key)
    inputs.update(foreign)
    series = []
    for key, value in inputs.items():
        if '{' not in key:
            key = PREFIX + key + GUEST
        if value.isdecimal():
            value += '+0x50'
        series.append({'series': key, 'values': value})
    checks = [{
        'expr': 'count by (alertname) (ALERTS{alertstate="firing"})', 'eval_time': '20m',
        'exp_samples': [{'labels': f'{{alertname="{alert}"}}', 'value': 1} for alert in alerts],
    }]
    if minimum is not None:
        cert_name, value = minimum
        metric = 'hermes_mtls:certificate_expiration_timestamp_seconds'
        checks.append({'expr': metric + f'{{name="{cert_name}"}}', 'eval_time': '20m',
                       'exp_samples': [{'labels': metric + f'{{name="{cert_name}",namespace="hermes-webapp"}}',
                                        'value': value}]})
    if quality is not None:
        cert_name, alerts = quality
        checks.append({'expr': 'count by (alertname,name) (ALERTS{alertstate="firing",'
                       'alertname=~"HermesCertificateMetric(Duplicate|Conflict)"})', 'eval_time': '20m',
                       'exp_samples': [{'labels': f'{{alertname="{alert}",name="{cert_name}"}}', 'value': 1}
                                       for alert in alerts]})
    return {'name': name, 'interval': '30s', 'input_series': series, 'promql_expr_test': checks}


def test_cases():
    frontend = 'hermes-webapp-tls'
    client_ca = 'hermes-client-ca'
    duplicate = 'HermesCertificateMetricDuplicate'
    conflict = 'HermesCertificateMetricConflict'
    also = 'namespace="hermes-webapp",job="another-scrape"'
    exported = 'namespace="cert-manager",exported_namespace="hermes-webapp",job="exported-scrape"'
    return [
        scenario('all sources healthy', {}),
        scenario('failed target', {'up'+GUEST: '0'}, ['HermesGuestExporterUnavailable', 'HermesGuestStatusStale'],
                 absent=[k for k in BASE if '{' not in k or k.startswith('node_textfile')]),
        scenario('target no longer selected', {}, ['HermesGuestExporterUnavailable', 'HermesGuestStatusStale'],
                 absent=[k for k in BASE if k.endswith(GUEST) or '{' not in k]),
        scenario('textfile parser error', {'node_textfile_scrape_error'+GUEST: '1'}, ['HermesGuestTextfileError']),
        scenario('exporter alive but proof stale', {'check_timestamp_seconds': '1'}, ['HermesGuestStatusStale']),
        scenario('future guest timestamp', {'check_timestamp_seconds': '601+30x50'}, ['HermesGuestStatusStale']),
        scenario('other target cannot mask missing guest proof', {}, ['HermesGuestStatusStale'],
                 absent=['check_timestamp_seconds'], foreign={PREFIX+'check_timestamp_seconds{job="unrelated",instance="other"}': '0+30x50'}),
        scenario('incomplete guest metrics', {}, ['HermesGuestStatusStale'], absent=['renewal_ok']),
        scenario('healthy delivery does not mask guest renewal failure', {'renewal_ok': '0'}, ['HermesGuestRenewalFailed']),
        scenario('activation pending even with serving bit set', {'transaction_pending': '1'}, ['HermesGuestActivationPending']),
        scenario('unverified serving only', {'served_verified': '0'}, ['HermesGuestServingNotVerified']),
        scenario('uninstalled leaf is not reported as expiring', {'installed': '0', 'installed_not_after_seconds': '0'}, ['HermesGuestLeafNotInstalled']),
        scenario('unreadable expiry for installed leaf', {'installed_not_after_seconds': '0'}, ['HermesGuestInstalledLeafExpiring']),
        scenario('installed leaf and trust expiry independent of issuer', {'installed_not_after_seconds': '1100', 'client_ca_not_after_seconds': '250000'},
                 ['HermesGuestInstalledLeafExpiring','HermesGuestClientTrustExpiring']),
        scenario('failed delivery Job before the staleness deadline', {SCHEDULE: '700', **FAILED_JOB},
                 ['HermesKubernetesDeliveryJobFailed']),
        scenario('a later successful delivery clears the Job failure', FAILED_JOB),
        scenario('another CronJob failure is not attributed to Hermes',
                 {SCHEDULE: '700'} | {key.replace('owner_name="hermes-server-leaf-delivery"',
                                                 'owner_name="another-cronjob"'): value
                                      for key, value in FAILED_JOB.items()}),
        scenario('Kubernetes delivery overdue even while guest is healthy', {SCHEDULE: '0'}, ['HermesKubernetesDeliveryStale']),
        scenario('Kubernetes delivery metric absent', {}, ['HermesKubernetesDeliveryStale'], absent=[SCHEDULE]),
        scenario('Kubernetes delivery timestamp in future', {SCHEDULE: '601+30x50'}, ['HermesKubernetesDeliveryStale']),
        scenario('Kubernetes suspended even with recent delivery', {SUSPEND: '1'}, ['HermesKubernetesDeliverySuspended']),
        scenario('Kubernetes delivery suspension state absent', {}, ['HermesKubernetesDeliveryScheduleMissing'], absent=[SUSPEND]),
        scenario('frontend leaf expiry', {cert('hermes-webapp-tls'): '1000'}, ['HermesLeafCertificateExpiring']),
        scenario('dedicated client CA expiry with honorLabels off',
                 {cert('hermes-client-ca','namespace="cert-manager",exported_namespace="hermes-webapp"'): '1000'},
                 ['HermesDedicatedClientCAExpiring'], absent=[cert('hermes-client-ca')]),
        scenario('missing frontend expiry even if same name exists in another namespace', {}, ['HermesCertificateMetricMissing'],
                 absent=[cert('hermes-webapp-tls')], foreign={cert('hermes-webapp-tls','namespace="unrelated"'): '10000000'}),
        scenario('equal duplicate is not an expiration conflict', {cert(frontend, also): '10000000'},
                 [duplicate], minimum=(frontend, 10000000), quality=(frontend, [duplicate])),
        scenario('conflicting duplicate still alerts on earliest leaf expiration', {cert(frontend, also): '1000'},
                 [duplicate, conflict, 'HermesLeafCertificateExpiring'], minimum=(frontend, 1000),
                 quality=(frontend, [duplicate, conflict])),
        scenario('mixed namespace layouts count the same certificate as duplicates',
                 {cert(frontend, exported): '10000000'}, [duplicate], minimum=(frontend, 10000000),
                 quality=(frontend, [duplicate])),
        scenario('mixed namespace layouts preserve earliest client CA expiration', {cert(client_ca, exported): '1234'},
                 [duplicate, conflict, 'HermesDedicatedClientCAExpiring'], minimum=(client_ca, 1234),
                 quality=(client_ca, [duplicate, conflict])),
        scenario('a single series for each of two different certificates is not a duplicate',
                 {cert(frontend): '11000000'}, minimum=(frontend, 11000000), quality=(frontend, [])),
        scenario('unrelated namespace cannot manufacture a conflict or lower the minimum',
                 {cert(frontend, 'namespace="unrelated",exported_namespace="hermes-webapp"'): '1000'},
                 minimum=(frontend, 10000000), quality=(frontend, [])),
        scenario('stale second series clears duplicate and conflict and restores remaining minimum',
                 {cert(frontend, also): '1000+0x17 stale'}, minimum=(frontend, 10000000), quality=(frontend, [])),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('promtool', type=lambda value: Path(value).resolve())
    parser.add_argument('--rules', type=Path, nargs=2, default=[
        ROOT/'guest-rules.yaml', ROOT/'cluster-rules.yaml'])
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as path:
        temp = Path(path)
        rules = []
        for spec in args.rules:
            file = temp/spec.name
            file.write_text(yaml.safe_dump(yaml.safe_load(spec.read_text())['spec'], sort_keys=False))
            rules.append(file.name)
        test = temp/'test.yaml'
        cases = test_cases()
        print(f'{len(cases)} scenarios', flush=True)
        test.write_text(yaml.safe_dump({'rule_files': rules, 'evaluation_interval': '30s', 'tests': cases}, sort_keys=False))
        subprocess.run([str(args.promtool), 'check', 'rules', *rules], cwd=temp, check=True, timeout=20)
        subprocess.run([str(args.promtool), 'test', 'rules', test.name], cwd=temp, check=True, timeout=20)


if __name__ == '__main__':
    main()
