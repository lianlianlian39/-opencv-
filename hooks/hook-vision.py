# This interpreter's ssl.py can require a sidecar distrust policy at
# context construction. Preserve it verbatim; stock Python needs no extra file.
import ssl
from pathlib import Path

ssl_module = Path(ssl.__file__)
policy = ssl_module.with_name('codex-rejected-cas.pem')
datas = []
if ssl_module.is_file() and policy.name.encode('ascii') in ssl_module.read_bytes():
    if not policy.is_file():
        raise RuntimeError('Required TLS policy file missing from build interpreter: '+policy.name)
    datas.append((str(policy), '.'))
