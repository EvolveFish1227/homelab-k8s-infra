"""Local real exporter/Prometheus test; run inside a private network namespace."""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

import yaml
from test_publisher import POINTS, PREFIX, SCRIPT, snapshot

UNITS = SCRIPT.parent / 'monitoring'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


@contextmanager
def daemon(log, args):
    with log.open('w+') as stream, subprocess.Popen(args, stdout=stream, stderr=stream) as proc:
        try:
            yield proc
        except Exception:
            stream.seek(0)
            print(stream.read()[-3500:], file=sys.stderr)
            raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(4)


def wait_for(probe, msg):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(0.2)
    raise AssertionError(msg)


def scrape_config(target):
    spec = yaml.safe_load((UNITS / 'hermes-mtls-guest-scrape.yaml').read_text())['spec']
    assert spec['scheme'] == 'HTTP'
    assert spec['staticConfigs'][0]['targets'] == ['192.168.122.10:9913']
    def relabel(items):
        keys = {'sourceLabels': 'source_labels', 'targetLabel': 'target_label'}
        return [{keys.get(key, key): val for key, val in item.items()} for item in items]

    return {'job_name': 'scrapeConfig/monitoring/hermes-mtls-guest',
            'scheme': spec['scheme'].lower(), 'metrics_path': spec['metricsPath'],
            'scrape_interval': spec['scrapeInterval'], 'scrape_timeout': spec['scrapeTimeout'],
            'sample_limit': spec['sampleLimit'],
            'static_configs': [{'targets': [target], 'labels': spec['staticConfigs'][0]['labels']}],
            'relabel_configs': relabel(spec['relabelings']),
            'metric_relabel_configs': relabel(spec['metricRelabelings'])}


def run(prometheus, promtool, exporter, workspace):
    with tempfile.TemporaryDirectory(dir=workspace) as path, ExitStack() as stack:
        temp = Path(path)
        export = temp / 'export'
        export.mkdir()
        source = temp / 'status-input.prom'
        source.write_text(snapshot(POINTS), encoding='ascii')
        subprocess.run([sys.executable, '-IB', str(SCRIPT), '--relay-guest-status', str(source),
                        '--output', str(export/'status.prom')], check=True, timeout=4)
        source.unlink()  # no exporter access to the source is needed
        target = f'127.0.0.1:{free_port()}'
        unit = (UNITS/'hermes-mtls-metrics-exporter.service').read_text()
        line = next(line for line in unit.splitlines() if line.startswith('ExecStart='))
        flags = shlex.split(line.removeprefix('ExecStart='))[1:]
        flags = [arg.replace('directory=/export', f'directory={export}')
                 .replace('${HERMES_MTLS_METRICS_LISTEN}', target) for arg in flags]
        node = stack.enter_context(daemon(temp/'node.log', [exporter, *flags]))

        def wire():
            with urlopen(f'http://{target}/metrics', timeout=1) as response:
                return response.read(65536).decode('ascii')

        wait_for(wire, 'fixture node_exporter did not listen')
        text = wire()
        raw = {line.split()[0] for line in text.splitlines() if not line.startswith('#')}
        assert {name for name in raw if name.startswith(PREFIX)} == {PREFIX+k for k in POINTS}, raw
        assert not any(name.startswith(('go_', 'process_', 'node_cpu_', 'node_uname_', 'node_filesystem_'))
                       for name in raw), raw
        for name in POINTS:
            assert f'# TYPE {PREFIX}{name} gauge\n' in text, name
        assert 'node_textfile_scrape_error 0\n' in text
        print('PASS wire: seven typed gauges, no default system/runtime collectors')

        config = scrape_config(target)
        config_path = temp/'prom.yaml'
        config_path.write_text(yaml.safe_dump({'scrape_configs': [config]}))
        subprocess.run([promtool, 'check', 'config', str(config_path)], check=True, timeout=8)
        config.update(scrape_interval='1s', scrape_timeout='900ms')
        config_path.write_text(yaml.safe_dump({'scrape_configs': [config]}))
        origin = f'127.0.0.1:{free_port()}'
        stack.enter_context(daemon(temp/'prom.log', [prometheus, f'--config.file={config_path}',
                                    f'--storage.tsdb.path={temp}/tsdb', f'--web.listen-address={origin}']))

        def query(expr):
            with urlopen(f'http://{origin}/api/v1/query?' + urlencode({'query': expr}), timeout=1) as r:
                result = json.load(r)
            assert result['status'] == 'success', result
            return result['data']['result']

        selector = '{job="hermes-mtls-guest",instance="ai-dev"}'
        def sample(expr):
            result = query(expr)
            return float(result[0]['value'][1]) if len(result) == 1 else None

        wait_for(lambda: sample(PREFIX + 'check_timestamp_seconds' + selector) == POINTS['check_timestamp_seconds'],
                 'Prometheus did not store guest proof at the expected labelset')
        assert sample('up'+selector) == 1
        assert sample('node_textfile_scrape_error'+selector) == 0
        for name, value in POINTS.items():
            assert sample(PREFIX+name+selector) == value, name
        assert query('node_textfile_mtime_seconds'+selector) == []
        print('PASS Prometheus: one series for each exact value and unchanged guest timestamp; file mtime filtered')
        (export/'bad.prom').write_text('not a valid sample\n')
        wait_for(lambda: sample('node_textfile_scrape_error'+selector) == 1,
                 'Prometheus did not observe the exporter parser failure')
        assert sample(PREFIX+'renewal_ok'+selector) == 0
        print('PASS parser negative control: error reached Prometheus; valid unhealthy series remained')
        node.terminate()
        node.wait(4)
        wait_for(lambda: sample('up'+selector) == 0, 'Prometheus did not observe exporter shutdown')
        print('PASS exporter negative control: real scrape reports up=0 after isolated process exit')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    for name in ('prometheus', 'promtool', 'exporter'):
        parser.add_argument(name, type=os.path.abspath)
    parser.add_argument('workspace', type=Path)
    args = parser.parse_args()
    run(args.prometheus, args.promtool, args.exporter, args.workspace)
