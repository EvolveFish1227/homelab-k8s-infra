"""Read-only expiry/delivery check; JSON input from two exact successful kubectl reads."""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile

NS='hermes-webapp'
EXPECTED={'hermes-backend-server':3,'hermes-traefik-client':3,'hermes-client-ca':45}
GUEST_FLAGS={'installed','served_verified','transaction_pending','renewal_ok'}
GUEST_TIMES={'check_timestamp_seconds','installed_not_after_seconds','client_ca_not_after_seconds'}
GUEST_PREFIX='hermes_mtls_guest_'


def when(value):
    if not isinstance(value,str): raise ValueError('missing timestamp')
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    if result.tzinfo is None: raise ValueError('missing timezone')
    return result


def check(evidence, now):
    objects=evidence['certificates']['items']
    names=[x['metadata']['name'] for x in objects]
    if set(names)!=set(EXPECTED) or len(names)!=len(EXPECTED): raise ValueError('missing, duplicate or unexpected Cert objects')
    for x in objects:
        m=x['metadata']; name=m['name']; status=x['status']
        if m['namespace']!=NS or x.get('kind')!='Certificate' or m.get('deletionTimestamp'):
            raise ValueError(f'{name}: wrong certificate identity')
        if not any(c['type']=='Ready' and c['status']=='True' for c in status.get('conditions',[])):
            raise ValueError(f'{name}: not Ready')
        if when(status['notAfter'])<=now+timedelta(days=EXPECTED[name]):
            raise ValueError(f'{name}: expiration at/below {EXPECTED[name]}-day threshold')
    job=evidence['delivery']; m=job['metadata']
    if (job.get('kind'),m['namespace'],m['name'])!=('CronJob',NS,'hermes-server-leaf-delivery') or job['spec'].get('suspend'):
        raise ValueError('wrong/suspended delivery CronJob')
    delta=now-when(job['status']['lastSuccessfulTime'])
    if delta>timedelta(minutes=15) or delta < -timedelta(minutes=1):
        raise ValueError('delivery success stale or clock mismatch')


def read_guest(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'r', encoding='ascii') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError('guest snapshot is not a regular file')
        data=stream.read(4097)
    points={}
    for line in data.splitlines():
        match=re.fullmatch(GUEST_PREFIX+r'([a-z_]+) ([0-9]{1,12})',line)
        if not match or match[1] in points:
            raise ValueError('invalid/duplicate guest metric')
        points[match[1]]=int(match[2])
    if len(data)>4096 or points.keys()!=GUEST_FLAGS|GUEST_TIMES or any(points[k] not in (0,1) for k in GUEST_FLAGS):
        raise ValueError('incomplete or invalid guest snapshot')
    return points


def publish_guest(path, body):
    # The destination parent is dedicated to this one publisher. The exporter
    # gets a read-only view. Temporary files never end in .prom.
    try:
        with path.open('rb') as stream:
            if stream.read(len(body) + 1) == body:
                return
    except FileNotFoundError:
        pass
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.status-', delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(body)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def check_guest(points,now):
    now=now.timestamp()
    if not -60<=now-points['check_timestamp_seconds']<=180:
        raise ValueError('guest status stale or clock mismatch')
    if not points['installed']:
        raise ValueError('guest has no installed leaf')
    if not points['served_verified'] or points['transaction_pending']:
        raise ValueError('actively served certificate was not verified')
    if not points['renewal_ok']:
        raise ValueError('guest renewal failed')
    if points['installed_not_after_seconds']<=now+259200:
        raise ValueError('installed guest leaf expires within three days')
    if points['client_ca_not_after_seconds']<=now+3888000:
        raise ValueError('installed client CA anchor expires within 45 days or is unreadable')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    opts=parser.add_mutually_exclusive_group()
    opts.add_argument('--guest-status',type=Path,help='also check an independently collected guest snapshot')
    opts.add_argument('--relay-guest-status',type=Path,help='canonicalize only the allowed metrics, including unhealthy samples')
    parser.add_argument('--output', type=Path, help='atomically publish relay output to a dedicated file')
    args=parser.parse_args()
    if args.output and not args.relay_guest_status:
        parser.error('--output requires --relay-guest-status')
    if args.relay_guest_status:
        try:
            points = sorted(read_guest(args.relay_guest_status).items())
            if args.output:
                body = ''.join(f'# TYPE {GUEST_PREFIX}{key} gauge\n{GUEST_PREFIX}{key} {value}\n'
                               for key, value in points)
                publish_guest(args.output, body.encode('ascii'))
            else:
                sys.stdout.write(''.join(f'{GUEST_PREFIX}{key} {value}\n' for key, value in points))
        except (OSError,ValueError) as error:
            sys.exit(f'FAIL guest snapshot: {error}')
        return 0
    now=datetime.now(timezone.utc)
    success=True
    try:
        check(json.load(sys.stdin),now)
    except (OSError,ValueError,TypeError,KeyError) as error:
        success=False
        print(f'FAIL cluster issuance/delivery: {error}',file=sys.stderr)
    else:
        print('PASS cluster issuance/delivery: named Certificates Ready and delivery fresh (inbox only)')
    if args.guest_status:
        try:
            check_guest(read_guest(args.guest_status),now)
        except (OSError,ValueError) as error:
            success=False
            print(f'FAIL guest installation/served verification: {error}',file=sys.stderr)
        else:
            print('PASS guest installation/served verification: fresh proof matches the installed leaf')
    else:
        print('NOT CHECKED: guest installation and served fingerprint')
    return 0 if success else 1


if __name__=='__main__':
    sys.exit(main())
