#!/usr/bin/python3
"""Bounded SSH receiver and one-purpose privileged server leaf installer."""
import base64
import binascii
from datetime import datetime, timezone
import grp
import hashlib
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
    signal.alarm(15)
    parcel = sys.stdin.buffer.read(MAX+1)
    decode(parcel)
    with tempfile.NamedTemporaryFile(dir=ROOT/'inbox', delete=False) as out:
        p=Path(out.name)
        try:
            out.write(parcel)
            out.flush()
            os.fsync(out.fileno())
            os.replace(p, ROOT/'inbox/pending')
        finally:
            p.unlink(missing_ok=True)
    print('STAGED (not yet installed)')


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
    end=crypto('x509','-in',path,'-noout','-enddate','-dateopt','iso_8601').decode().strip().removeprefix('notAfter=')
    return hashlib.sha256(der).hexdigest(), datetime.fromisoformat(end.replace('Z','+00:00')).timestamp()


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


def activate(versions, target, check, restore):
    current=versions/'current'
    prev=os.readlink(current) if current.is_symlink() else None
    switch(versions,target)
    try:
        check()
    except Exception:
        if prev:
            switch(versions,prev)
            restore()
        else:
            current.unlink()
        raise


def ctl(*args, checked=True):
    return subprocess.run(['/usr/bin/systemctl',*args],stdin=subprocess.DEVNULL,check=checked,timeout=5).returncode


def probe(fingerprint):
    # TLS 1.3 presents the server leaf before its no-client-cert rejection. Do not send HTTP.
    for _ in range(10):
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
    return process_renewal()


def process_renewal():
    claim_dir=Path(tempfile.mkdtemp(dir=ROOT/'processing'))
    try:
        return process_claim(claim_dir/'parcel')
    finally:
        try:
            claim_dir.rmdir()
        except OSError:
            pass  # Keep a suspicious non-empty directory confined in the root-only processing path.


def process_claim(claim):
    pending=ROOT/'inbox/pending'; versions=ROOT/'keys'
    current=versions/'current'; claimed=False
    try:
        os.replace(pending,claim)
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
                group=grp.getgrnam('hermes-mtls').gr_gid
                os.chown(staging,0,group); staging.chmod(0o750)
                for item in staging.iterdir():
                    os.chown(item,0,group); item.chmod(0o640)
                active=ctl('is-active','--quiet','hermes-mtls.service',checked=False)==0
                def reload():
                    if active: ctl('reload','hermes-mtls.service')
                def accept():
                    reload()
                    if active: probe(fingerprint)
                def restore():
                    reload()
                    if active and prior: probe(prior[0])
                prior_version=os.readlink(current) if current.is_symlink() else None
                activate(versions,staging.name,accept,restore)
                keep={staging.name,prior_version}
                staging=None
                for folder in versions.glob('tmp*'):
                    if folder.name not in keep and not folder.is_symlink() and folder.is_dir():
                        shutil.rmtree(folder)
                print(f'installed leaf sha256={fingerprint}; served check={"verified" if active else "pending initial start"}')
        finally:
            if staging is not None: shutil.rmtree(staging)
            if claim.is_dir() and not claim.is_symlink():
                try:
                    claim.rmdir()
                except OSError:
                    pass
            else:
                claim.unlink(missing_ok=True)
    if not current.is_symlink():
        raise ValueError('no installed backend certificate')
    fp,end=details(current/'tls.crt')
    if end < time.time()+MIN_LIFE:
        raise ValueError('backend leaf expires within three days; alert and recover before expiry')
    print(f'backend leaf sha256={fp}; expires={datetime.fromtimestamp(end,timezone.utc).isoformat()}')


if __name__=='__main__':
    os.umask(0o077)
    try:
        if sys.argv[1:]==['receive'] and os.geteuid()!=0: receive()
        elif sys.argv[1:]==['renew'] and os.geteuid()==0: renew()
        else: raise ValueError('wrong operation or effective identity')
    except (ValueError,OSError,subprocess.SubprocessError) as error:
        print(f'Hermes leaf handler: {error}',file=sys.stderr)
        sys.exit(1)
