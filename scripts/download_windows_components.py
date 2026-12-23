"""Reproduce the exact approved DDN host; download only checksum-pinned Caddy."""
import hashlib
import tempfile
import urllib.request
from pathlib import Path
try:
    from scripts.windows_component_integrity import load_lock, read_regular, verify_winsw_bundle
    from scripts.build_winsw_candidate import build_pair
except ModuleNotFoundError:
    from windows_component_integrity import load_lock, read_regular, verify_winsw_bundle
    from build_winsw_candidate import build_pair


def download(destination):
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
    if destination.is_symlink() or destination.is_junction():
        raise ValueError('Unsafe component destination')
    lock=load_lock()
    # Never accept an old host or cached candidate instead of independent reproduction.
    with tempfile.TemporaryDirectory(prefix='ddn-winsw-build-') as name:
        work=Path(name)
        output=build_pair(work/'work',work/'output',work/'evidence')
        files=verify_winsw_bundle(output)
        for file,data in files.items():
            target=destination/file
            if target.exists() and read_regular(target)!=data:
                raise ValueError('Existing WinSW component differs')
        for file,data in files.items():
            target=destination/file
            if not target.exists():
                with target.open('xb') as stream:stream.write(data)
    item=lock['caddy'];target=destination/item['file']
    if target.exists():
        if hashlib.sha256(read_regular(target)).hexdigest()!=item['sha256']:
            raise ValueError('Existing Caddy component differs')
    else:
        with urllib.request.urlopen(item['url'],timeout=90) as response:
            data=response.read(64*1024*1024+1)
        if len(data)>64*1024*1024 or hashlib.sha256(data).hexdigest()!=item['sha256']:
            raise ValueError('Upstream Caddy integrity refused')
        with target.open('xb') as stream:stream.write(data)
    return lock


if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('--destination',required=True)
    download(p.parse_args().destination)
