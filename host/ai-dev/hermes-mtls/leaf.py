#!/usr/bin/python3
"""Bounded SSH receiver and one-purpose privileged server leaf installer."""
import base64
import binascii
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import grp
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path('/var/lib/hermes-mtls')
CA = Path('/etc/hermes-mtls/server-ca.pem')
CLIENT_CA = Path('/etc/hermes-mtls/client-ca.pem')
HOST = 'hermes-backend.homelab.com'
ADDRESS = ('192.168.122.10', 9443)
MAX = 24 * 1024
MIN_LIFE = 3 * 24 * 3600


def decode(parcel):
    if len(parcel) > MAX:
        raise ValueError('parcel exceeds cap')
    parts = parcel.split(b'\n')
    if len(parts) != 4 or parts[0] != b'hermes-server-leaf-v1' or parts[-1]:
        raise ValueError('invalid parcel framing')
    try:
        cert, key = (base64.b64decode(x, validate=True) for x in parts[1:3])
    except binascii.Error as error:
        raise ValueError('bad base64') from error
    pem = rb'\r?\n(?:[A-Za-z0-9+/=]+\r?\n)+'
    if not re.fullmatch(rb'(?:-----BEGIN CERTIFICATE-----'+pem+rb'-----END CERTIFICATE-----\r?\n?)+', cert) or not re.fullmatch(
        rb'-----BEGIN PRIVATE KEY-----'+pem+rb'-----END PRIVATE KEY-----\r?\n?', key
    ):
        raise ValueError('expected certificate and unencrypted PKCS8 key')
    return cert, key


def receive():
    if os.environ.get('SSH_ORIGINAL_COMMAND') != 'deliver-v1':
        raise ValueError('command refused')
    with exclusive(ROOT/'receive.lock'):
        clean_incoming()
        signal.alarm(15)
        try:
            parcel=sys.stdin.buffer.read(MAX+1)
            decode(parcel)
            atomic_write(ROOT/'inbox/pending',parcel,0o600,tempname='.incoming')
        finally:
            signal.alarm(0)
    print('STAGED (not yet installed)')


@contextmanager
def exclusive(path):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def sync_dir(path):
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def atomic_write(path, content, mode, tempname=None):
    temporary=path.with_name(tempname or '.'+path.name+'.next')
    temporary.unlink(missing_ok=True)
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,mode)
    try:
        with os.fdopen(fd,'wb') as out:
            os.fchmod(out.fileno(),mode)
            out.write(content); out.flush(); os.fsync(out.fileno())
        os.replace(temporary,path)
        sync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def clean_incoming():
    inbox=ROOT/'inbox'
    (inbox/'.incoming').unlink(missing_ok=True)
    # Bound migration cleanup of the previous receiver's random temporary files.
    with os.scandir(inbox) as entries:
        for item in islice(entries,64):
            if re.fullmatch(r'tmp[a-z0-9_]{8}',item.name) and item.is_file(follow_symlinks=False):
                if item.stat(follow_symlinks=False).st_mtime < time.time()-120:
                    Path(item.path).unlink(missing_ok=True)


def read_claim(path, uid):
    fd=os.open(path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as source:
        info=os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1 or info.st_size > MAX:
            raise ValueError('bad spool owner/type/size')
        return source.read(MAX+1)


def crypto(*args):
    r=subprocess.run(['/usr/bin/openssl',*map(str,args)],stdin=subprocess.DEVNULL,capture_output=True,timeout=4)
    if r.returncode:
        raise ValueError(f'openssl {args[0]} validation failed')
    return r.stdout


def details(path):
    der=crypto('x509','-in',path,'-outform','DER')
    return hashlib.sha256(der).hexdigest(), not_after(crypto('x509','-in',path,'-noout','-enddate','-dateopt','iso_8601'))


def not_after(output):
    end=output.decode().strip().removeprefix('notAfter=')
    return datetime.fromisoformat(end.replace('Z','+00:00')).timestamp()


def client_ca_expiry(path):
    with path.open('rb') as stream:
        data=stream.read(65537)
    anchors=re.findall(rb'-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?-----END CERTIFICATE-----',data)
    if len(data)>65536 or not (1<=len(anchors)<=4):
        raise ValueError('invalid client CA bundle budget')
    return min(not_after(subprocess.run(['/usr/bin/openssl','x509','-noout','-enddate','-dateopt','iso_8601'],
                       input=pem,capture_output=True,check=True,timeout=4).stdout) for pem in anchors)


def validate(cert, key, ca, directory):
    certificate=directory/'tls.crt'; private=directory/'tls.key'
    certificate.write_bytes(cert); private.write_bytes(key)
    crypto('verify','-no-CApath','-no-CAstore','-CAfile',ca,'-untrusted',certificate,
           '-purpose','sslserver','-verify_hostname',HOST,certificate)
    sans=crypto('x509','-in',certificate,'-noout','-ext','subjectAltName').decode().splitlines()
    if len(sans)!=2 or sans[1].strip()!=f'DNS:{HOST}':
        raise ValueError('wrong or additional SAN')
    eku=crypto('x509','-in',certificate,'-noout','-ext','extendedKeyUsage').decode().splitlines()
    if len(eku)!=2 or eku[1].strip()!='TLS Web Server Authentication':
        raise ValueError('expected server-only extended key usage')
    if crypto('x509','-in',certificate,'-pubkey','-noout') != crypto('pkey','-in',private,'-passin','pass:','-pubout'):
        raise ValueError('leaf and key do not match')
    result=details(certificate)
    if result[1] < time.time() + MIN_LIFE:
        raise ValueError('new leaf expiry too near')
    return result


def switch(versions, version):
    link=versions/'.switch'
    link.unlink(missing_ok=True)
    link.symlink_to(version)
    os.replace(link,versions/'current')
    sync_dir(versions)


def current_version(versions):
    current=versions/'current'
    if current.is_symlink():
        target=os.readlink(current)
        if not re.fullmatch(r'tmp[-_a-z0-9]+',target):
            raise ValueError('invalid current leaf version')
        return target
    if current.exists():
        raise ValueError('current leaf is not a managed symlink')
    return None


def load_state(versions):
    try:
        state=json.loads((versions/'activation.json').read_text())
    except FileNotFoundError:
        return None
    if not isinstance(state,dict) or state.get('phase') not in ('staged','activated','verified','rollback'):
        raise ValueError('invalid activation journal')
    for path in (state.get('target'),state.get('previous')):
        if path is not None and (not isinstance(path,str) or not re.fullmatch(r'tmp[-_a-z0-9]+',path)):
            raise ValueError('invalid journal version')
    if (not state.get('target') or not isinstance(state.get('fingerprint'),str)
            or not re.fullmatch(r'[0-9a-f]{64}',state['fingerprint'])
            or (state['phase']=='rollback' and not state.get('previous'))):
        raise ValueError('incomplete activation journal')
    return state


def save_state(versions,state):
    atomic_write(versions/'activation.json',json.dumps(state,sort_keys=True).encode()+b'\n',0o600)
    return state


def stage_activation(versions,target,fingerprint):
    previous=current_version(versions)
    return save_state(versions,{'phase':'staged','target':target,'previous':previous,'fingerprint':fingerprint})


def reconcile(versions,active,reload,check):
    current=current_version(versions)
    state=load_state(versions)
    if state is None:
        if current is None:
            return None
        # Adopt legacy on-disk layout as unverified, not a known-good activation.
        fp,_=details(versions/current/'tls.crt')
        state=save_state(versions,{'phase':'activated','target':current,'previous':None,'fingerprint':fp})
    target, previous=state['target'],state['previous']
    if current not in (target,previous):
        raise ValueError('current link disagrees with activation journal')
    if state['phase']!='rollback' and details(versions/target/'tls.crt')[0]!=state['fingerprint']:
        raise ValueError('candidate leaf disagrees with activation journal')
    if state['phase']=='staged':
        if current!=target:
            switch(versions,target)
        state=save_state(versions,{**state,'phase':'activated'})
        current=target
    if state['phase']=='rollback':
        if current!=previous:
            switch(versions,previous)
        if not active:
            return state
        fp,_=details(versions/previous/'tls.crt')
        ensure_served(fp,reload,check)
        return save_state(versions,{'phase':'verified','target':previous,'previous':None,
                                    'fingerprint':fp,'rejected':state['fingerprint']})
    fp=state['fingerprint']
    if current!=target:
        raise ValueError('installed leaf disagrees with activation journal')
    if not active:
        return state
    try:
        ensure_served(fp,reload,check)
    except (ValueError,OSError,subprocess.SubprocessError):
        if previous and state['phase']=='activated':
            save_state(versions,{**state,'phase':'rollback'})
            reconcile(versions,active,reload,check)
        raise
    if state['phase']!='verified':
        return save_state(versions,{**state,'phase':'verified'})
    return state


def ensure_served(fingerprint,reload,check):
    try:
        check(fingerprint)
    except (ValueError,OSError):
        reload()
        check(fingerprint)


def ctl(*args, checked=True):
    return subprocess.run(['/usr/bin/systemctl',*args],stdin=subprocess.DEVNULL,check=checked,timeout=5).returncode


def probe(fingerprint):
    # TLS 1.3 presents the server leaf before its no-client-cert rejection. Do not send HTTP.
    for _ in range(6):
        try:
            context=ssl.create_default_context(cafile=str(CA))
            context.minimum_version=ssl.TLSVersion.TLSv1_3
            with socket.create_connection(ADDRESS,timeout=.5) as conn:
                with context.wrap_socket(conn,server_hostname=HOST) as wrapped:
                    if hashlib.sha256(wrapped.getpeercert(binary_form=True)).hexdigest()==fingerprint:
                        return
        except OSError:
            pass
        time.sleep(.25)
    raise ValueError('renewed server leaf not proved on a new TLS connection')


def renew():
    with exclusive(ROOT/'renew.lock'):
        versions=ROOT/'keys'
        # Clear old proof before any link or listener change, including an interrupted run.
        publish_status(versions,verified=False,ok=False)
        try:
            verified=process_renewal(versions)
        except (ValueError,OSError,subprocess.SubprocessError):
            publish_status(versions,verified=False,ok=False)
            raise
        publish_status(versions,verified=verified,ok=True)


def publish_status(versions,verified,ok):
    installed=False; expiry=0; pending=True
    try:
        selected=current_version(versions)
        state=load_state(versions)
        pending=bool(state and state['phase']!='verified')
        if selected:
            _,expiry=details(versions/selected/'tls.crt')
            installed=True
    except (ValueError,OSError,subprocess.SubprocessError):
        verified=False; ok=False
    try:
        client_ca_end=int(client_ca_expiry(CLIENT_CA))
    except (ValueError,OSError,subprocess.SubprocessError):
        client_ca_end=0
    points={
        'check_timestamp_seconds':int(time.time()), 'installed':int(installed),
        'installed_not_after_seconds':int(expiry), 'served_verified':int(verified and installed),
        'transaction_pending':int(pending), 'renewal_ok':int(ok),
        'client_ca_not_after_seconds':client_ca_end,
    }
    atomic_write(ROOT/'status.prom',''.join(f'hermes_mtls_guest_{k} {v}\n' for k,v in points.items()).encode(),0o644)


def process_renewal(versions):
    try:
        with exclusive(ROOT/'receive.lock'):
            clean_incoming()
    except BlockingIOError:
        pass  # A live receiver owns the temporary file.
    active=ctl('is-active','--quiet','hermes-mtls.service',checked=False)==0
    def reload(): ctl('reload','hermes-mtls.service')
    journal=load_state(versions)
    # Resolve interrupted transactions first. A completed transaction does not
    # require the old leaf to pass TLS before accepting a valid replacement.
    if journal and journal['phase']!='verified':
        state=reconcile(versions,active,reload,probe)
    else:
        state=reconcile(versions,False,reload,probe)  # Check the disk/journal invariant.
        if state and state['phase']!='verified':
            state=reconcile(versions,active,reload,probe)  # First run over a legacy link.
        else:
            state=process_claim(versions,state,active,reload)
        if state is None:
            state=reconcile(versions,active,reload,probe)
    selected=current_version(versions)
    if not selected:
        raise ValueError('no installed backend certificate')
    fp,end=details(versions/selected/'tls.crt')
    if end < time.time()+MIN_LIFE:
        raise ValueError('backend leaf expires within three days; alert and recover before expiry')
    keep={selected,state['target'],state['previous']}
    for folder in versions.glob('tmp*'):
        if folder.name not in keep and not folder.is_symlink() and folder.is_dir():
            shutil.rmtree(folder)
    print(f'backend leaf sha256={fp}; phase={state["phase"]}; expires={datetime.fromtimestamp(end,timezone.utc).isoformat()}')
    return active and state['phase']=='verified'


def process_claim(versions,state,active,reload):
    pending=ROOT/'inbox/pending'; claim=ROOT/'processing/parcel'
    current=versions/'current'; claimed=False
    if claim.exists() or claim.is_symlink():
        claimed=True  # Resume an interrupted claim before moving the latest delivery.
    else:
        try:
            os.replace(pending,claim)
            sync_dir(claim.parent); sync_dir(pending.parent)
            claimed=True
        except FileNotFoundError:
            pass
    if claimed:
        staging=Path(tempfile.mkdtemp(dir=versions))
        try:
            parcel=read_claim(claim,pwd.getpwnam('hermes-certdrop').pw_uid)
            cert,key=decode(parcel)
            fingerprint, expiry=validate(cert,key,CA,staging)
            prior=details(current/'tls.crt') if current.is_symlink() else None
            if not prior or prior[0]!=fingerprint:
                if prior and expiry<=prior[1]:
                    raise ValueError('refusing stale or rollback leaf')
                if state and fingerprint==state.get('rejected'):
                    raise ValueError('refusing a previously rejected leaf; deliver a new revision')
                group=grp.getgrnam('hermes-mtls').gr_gid
                os.chown(staging,0,group); staging.chmod(0o750)
                for item in staging.iterdir():
                    os.chown(item,0,group); item.chmod(0o640)
                    with item.open('rb') as handle: os.fsync(handle.fileno())
                sync_dir(staging); sync_dir(versions)
                target=staging.name
                # Do not remove this directory if a journal write got as far as its rename.
                staging=None
                stage_activation(versions,target,fingerprint)
                return reconcile(versions,active,reload,probe)
        finally:
            if staging is not None: shutil.rmtree(staging)
            if claim.is_dir() and not claim.is_symlink():
                try:
                    claim.rmdir()
                except OSError:
                    pass
            else:
                claim.unlink(missing_ok=True)
            sync_dir(claim.parent)


if __name__=='__main__':
    os.umask(0o077)
    try:
        if sys.argv[1:]==['receive'] and os.geteuid()!=0: receive()
        elif sys.argv[1:]==['renew'] and os.geteuid()==0: renew()
        else: raise ValueError('wrong operation or effective identity')
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        print(f'Hermes leaf handler: {error}',file=sys.stderr)
        sys.exit(1)
