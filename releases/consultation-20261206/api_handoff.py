"""Prepare a second API and tunnel connector before draining the old API."""
import time,json,os
from pathlib import Path
import httpx

API='china2go-consultation-api-standby'
TUNNEL='china2go-consultation-tunnel-standby'

def wait_url(url,check,seconds=60):
    end=time.monotonic()+seconds
    while time.monotonic()<end:
        try:
            response=httpx.get(url,timeout=3)
            if check(response):return
        except Exception:pass
        time.sleep(.5)
    raise RuntimeError('readiness_failed:'+url)


def restore_canonical_transport(base):
    """Keep the temporary origin until the canonical origin is serving again."""
    base.cmd('systemctl','start','china2go-api')
    wait_url('http://127.0.0.1:8000/openapi.json',lambda r:r.status_code==200)
    base.cmd('systemctl','start','china2go-cloudflared')
    wait_url('http://127.0.0.1:20241/ready',lambda r:r.status_code==200)
    for unit in (TUNNEL,API):
        if base.pid(unit):base.cmd('systemctl','stop',unit)
        # Transient units are collected once inactive; do not reset main units.


def handoff(base,back):
    try:
        _handoff(base,back)
    except Exception:
        # This restores reachability only. The publisher owns code rollback.
        # Never stop a working standby before the original origin is ready.
        restore_canonical_transport(base)
        raise


def _handoff(base,back):
    root=Path('/opt/china2go-ai')
    original=Path('/etc/cloudflared/config.yml').read_bytes()
    assert original.count(b'http://127.0.0.1:8000')==1
    temporary=back/'standby-tunnel.yml'
    temporary.write_bytes(original.replace(b'http://127.0.0.1:8000',b'http://127.0.0.1:8001'))
    temporary.chmod(0o600)
    old_api=base.pid('china2go-api');old_tunnel=base.pid('china2go-cloudflared')
    assert old_api and old_tunnel
    base.cmd('systemd-run','--unit='+API,'--property=User=china2go','--property=Group=china2go',
        '--property=WorkingDirectory='+str(root/'backend'),'--property=MemoryMax=900M',
        '--property=KillSignal=SIGTERM','--property=TimeoutStopSec=120','--property=SendSIGKILL=no',
        str(root/'venv/bin/python'),'-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8001','--no-access-log')
    wait_url('http://127.0.0.1:8001/openapi.json',lambda r:r.status_code==200 and '/v1/auth/login' in r.json().get('paths',{}))
    wait_url('http://127.0.0.1:8001/v1/automation/route-products',lambda r:r.status_code==401)
    base.cmd('systemd-run','--unit='+TUNNEL,'--property=MemoryMax=200M',
        '--property=KillSignal=SIGTERM','--property=TimeoutStopSec=120','--property=SendSIGKILL=no',
        '/usr/bin/cloudflared','--no-autoupdate','--config',str(temporary),'tunnel',
        '--metrics','127.0.0.1:20242','--grace-period','30s','run')
    wait_url('http://127.0.0.1:20242/ready',lambda r:r.status_code==200)
    base.record({'phase':'api_standby_ready','old_api':old_api,'standby':base.pid(API)})
    # Both connectors serve working origins during propagation/drain.
    assert base.pid('china2go-cloudflared')==old_tunnel
    base.cmd('systemctl','stop','china2go-cloudflared')
    wait_url('http://127.0.0.1:20242/ready',lambda r:r.status_code==200)
    drop=Path('/etc/systemd/system/china2go-api.service.d/95-consultation-graceful.conf')
    drop.parent.mkdir(exist_ok=True)
    saved=back/'api-dropin-before.json'
    if not saved.exists():saved.write_text(json.dumps({'path':str(drop),'content':drop.read_text() if drop.exists() else None}))
    base.atomic(drop,b'[Service]\nKillSignal=SIGTERM\nTimeoutStopSec=120\nSendSIGKILL=no\n')
    base.cmd('systemctl','daemon-reload')
    assert base.pid('china2go-api')==old_api
    base.cmd('systemctl','stop','china2go-api')
    assert not Path('/proc/'+str(old_api)).exists()
    base.cmd('systemctl','start','china2go-api')
    wait_url('http://127.0.0.1:8000/openapi.json',lambda r:r.status_code==200 and '/v1/auth/login' in r.json().get('paths',{}))
    wait_url('http://127.0.0.1:8000/v1/automation/route-products',lambda r:r.status_code==401)
    assert Path('/etc/cloudflared/config.yml').read_bytes()==original
    base.cmd('systemctl','start','china2go-cloudflared')
    wait_url('http://127.0.0.1:20241/ready',lambda r:r.status_code==200)
    base.cmd('systemctl','stop',TUNNEL)
    base.cmd('systemctl','stop',API)
    base.record({'phase':'api_handoff_complete','api_pid':base.pid('china2go-api'),'tunnel_pid':base.pid('china2go-cloudflared')})
