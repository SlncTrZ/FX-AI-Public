"""Offline artifact and marker-aware dependency verification (requires packaging).

Consumes downloaded PyPI JSON records and artifacts; never imports the application.
"""
import hashlib
from pathlib import Path


def verify_artifact(path, expected):
    with Path(path).open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != expected:
        raise ValueError(f'hash mismatch: {Path(path).name}: {actual} != {expected}')
    return actual


def verify_closure(pins, metadata, environment):
    from packaging.markers import default_environment
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    target = {**default_environment(), **environment, 'extra': ''}
    normalized = {canonicalize_name(name): version for name, version in pins.items()}
    errors = []
    for parent, requirements in metadata.items():
        for raw in requirements or []:
            requirement = Requirement(raw)
            if requirement.marker and not requirement.marker.evaluate(target):
                continue
            name = canonicalize_name(requirement.name)
            if name not in normalized:
                errors.append(f'{parent}: missing {name}: {raw}')
            elif not requirement.specifier.contains(normalized[name]):
                errors.append(f'{parent}: incompatible {name}=={normalized[name]}: {raw}')
            if requirement.extras:
                errors.append(f'{parent}: dependency extras require explicit expansion: {raw}')
    return errors


def verify_target(lock, artifacts, target):
    """Check exact bytes plus archive metadata closure for CPython 3.12 targets.

    Does not execute sdists. Wheel tags and Python requirements are checked;
    selecting a cross-platform lock does not prove a Linux install or runtime.
    """
    import email
    import re
    import tarfile
    import zipfile
    from packaging.specifiers import SpecifierSet
    from packaging.tags import compatible_tags, cpython_tags
    from packaging.utils import canonicalize_name, parse_wheel_filename

    platforms = (['win_amd64'] if target == 'windows' else [
        'manylinux_2_28_x86_64', 'manylinux_2_27_x86_64',
        'manylinux_2_24_x86_64', 'manylinux_2_17_x86_64', 'manylinux2014_x86_64'])
    tags = set(cpython_tags((3, 12), platforms=platforms))
    tags.update(compatible_tags((3, 12), interpreter='cp312', platforms=platforms))
    pins, requirements, records = {}, {}, []
    for line in Path(lock).read_text().splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        match = re.fullmatch(r'([\w.-]+)==([^ ]+) --hash=sha256:([a-f0-9]{64})', line)
        if not match:
            raise ValueError(f'invalid lock entry: {line}')
        name, version, digest = match.groups()
        name = canonicalize_name(name)
        if name in pins:
            raise ValueError(f'duplicate pin: {name}')
        candidates = []
        for artifact in Path(artifacts).iterdir():
            if artifact.suffix == '.whl':
                wheel_name, wheel_version, _, wheel_tags = parse_wheel_filename(artifact.name)
                if wheel_name == name and str(wheel_version) == version and wheel_tags & tags:
                    candidates.append(artifact)
            elif artifact.name.endswith('.tar.gz') and canonicalize_name(artifact.name[:-7]) == canonicalize_name(f'{name}-{version}'):
                candidates.append(artifact)
        if len(candidates) != 1:
            raise ValueError(f'{name}: expected one compatible artifact, got {len(candidates)}')
        artifact = candidates[0]
        verify_artifact(artifact, digest)
        if artifact.suffix == '.whl':
            with zipfile.ZipFile(artifact) as archive:
                paths = [p for p in archive.namelist()
                         if p.endswith('.dist-info/METADATA') and p.count('/') == 1]
                if len(paths) != 1:
                    raise ValueError(f'{name}: invalid wheel metadata')
                data = archive.read(paths[0])
        else:
            with tarfile.open(artifact) as archive:
                members = [m for m in archive.getmembers() if m.name == f'{artifact.name[:-7]}/PKG-INFO']
                if len(members) != 1:
                    raise ValueError(f'{name}: missing source metadata')
                stream = archive.extractfile(members[0])
                if stream is None:
                    raise ValueError(f'{name}: unreadable source metadata')
                data = stream.read()
        info = email.message_from_bytes(data)
        if canonicalize_name(info['Name']) != name or info['Version'] != version:
            raise ValueError(f'{name}: metadata identity mismatch')
        if info['Requires-Python'] and not SpecifierSet(info['Requires-Python']).contains('3.12.0'):
            raise ValueError(f'{name}: incompatible Requires-Python')
        # Legacy pyaes sdist has no declared dependencies; install/pip check
        # provides an independent check after its isolated local build.
        pins[name] = version
        requirements[name] = info.get_all('Requires-Dist', [])
        records.append({'name': name, 'version': version, 'artifact': artifact.name, 'sha256': digest})
    environment = {'python_version': '3.12', 'python_full_version': '3.12.0',
                   'platform_python_implementation': 'CPython',
                   'sys_platform': 'win32' if target == 'windows' else 'linux',
                   'platform_system': 'Windows' if target == 'windows' else 'Linux',
                   'platform_machine': 'AMD64' if target == 'windows' else 'x86_64',
                   'os_name': 'nt' if target == 'windows' else 'posix'}
    errors = verify_closure(pins, requirements, environment)
    if errors:
        raise ValueError('\n'.join(errors))
    return {'target': target, 'packages': len(pins), 'closure_errors': errors, 'artifacts': records}


if __name__ == '__main__':
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', type=Path, required=True)
    parser.add_argument('--artifacts', type=Path, required=True)
    parser.add_argument('--target', choices=['linux', 'windows'], required=True)
    args = parser.parse_args()
    print(json.dumps(verify_target(args.lock, args.artifacts, args.target), indent=2))
