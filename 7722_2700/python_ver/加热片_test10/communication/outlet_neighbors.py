"""Identify WPS2 controllers already present in the Windows hotspot neighbor table."""
import concurrent.futures
import http.client
import ipaddress
import json
import os
import re
import subprocess


def identify(ip, mac):
    client = http.client.HTTPConnection(ip, timeout=1)
    try:
        client.request('POST', '/v3', b'{"info":{}}', {'Content-Type': 'application/json'})
        reply = client.getresponse()
        if reply.status != 200:
            return None
        info = json.loads(reply.read(16384))['info']
        device = mac.replace('-', '')[-6:].upper()
        if (info['model_name'].startswith('WPS2') and info['device_id'] == device
                and info['mac_address'].lower().replace(':', '-') == mac):
            return device
    except (OSError, http.client.HTTPException, ValueError, AttributeError, KeyError, TypeError):
        pass
    finally:
        client.close()
    return None


def hotspot_devices(host):
    if os.name != 'nt' or host.startswith('127.'):
        return set()
    try:
        ipaddress.IPv4Address(host)
        result = subprocess.run(['arp', '-a', '-N', host], capture_output=True, timeout=2,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        neighbors = re.findall(r'^\s*([\d.]+)\s+(ac-27-6e(?:-[0-9a-f]{2}){3})\s',
                               result.stdout.decode('ascii', 'ignore').lower(), re.M)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        return {d for d in pool.map(lambda args: identify(*args), neighbors) if d}
