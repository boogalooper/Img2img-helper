"""Install the runtime payload and manage the local Forge schema directory."""
from pathlib import Path
import hashlib
import json
import os
import sys
import tempfile
import threading

SCHEMA_FOLDER = 'forge-schemas'
MANIFEST = 'forge-schema-defaults.json'
IMPORTS = 'forge-schema-imports.json'
FILES = ('img2img-api.pyw', 'install_runtime_files.py')
SUPPORT_FILES = ('stop_server.ps1',)
SCHEMA_LOCK = threading.RLock()
DATA_MIGRATION = 'runtime-data-migrated.json'
PERSISTENT_DATA = (
    'state/runtime.json', 'state/translation.json',
    'updates/settings.json', 'updates/checked.json',
    'updates/release.json', 'updates/seen.json',
)
RUNTIME_DIRECTORIES = ('state', 'updates', 'cache/workflows', 'tmp/generation')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_checked(destination, data):
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.' + destination.name + '.', suffix='.new', dir=destination.parent)
    staged = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        if staged.read_bytes() != data:
            raise OSError(f'Copy verification failed: {destination}')
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def copy_checked(source, destination):
    if source.resolve() != destination.resolve():
        write_checked(destination, source.read_bytes())


def read_map(path):
    if not path.exists():
        return {}
    result = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(result, dict):
        raise ValueError(f'Invalid schema bookkeeping file: {path}')
    return result


def save_map(path, value):
    write_checked(path, (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8'))


def schema_files(folder):
    return sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == '.json'), key=lambda p: p.name.casefold())


def is_schema(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, UnicodeError, ValueError):
        return False
    return isinstance(data, dict) and (
        (data.get('kind') == 'photoshop-helper-forge-schema' and data.get('backend') == 'forge')
        or (path.name.casefold() == 'forge_model_hints.json' and data.get('kind') == 'img2img-helper-forge-model-hints'))


def install_defaults(payload, root):
    source = payload / SCHEMA_FOLDER
    target = root / SCHEMA_FOLDER
    if source.resolve() == target.resolve():
        return  # Repair from the installed BAT: the live directory is not a pristine payload.
    if not source.is_dir():
        raise FileNotFoundError(source)
    files = schema_files(source)
    if not files or not (source / 'forge_model_hints.json').is_file():
        raise ValueError(f'Incomplete Forge schema payload: {source}')
    if not all(is_schema(path) for path in files):
        raise ValueError(f'Invalid bundled JSON in {source}')
    target.mkdir(parents=True, exist_ok=True)
    manifest_path = root / MANIFEST
    previous = read_map(manifest_path)
    current = dict(previous)
    for path in files:
        name = path.name
        data = path.read_bytes()
        dest = target / name
        new_hash = digest(data)
        # Update untouched shipped schemas; never overwrite a user-edited file.
        if not dest.exists() or digest(dest.read_bytes()) in (previous.get(name), new_hash):
            write_checked(dest, data)
            current[name] = new_hash
        else:
            print(f'Keeping customized schema: {dest.name}')
    save_map(manifest_path, current)


def import_schemas(source, root, allow_invalid=False):
    """One-time import retaining file IDs, inheritance names and customized defaults.

    Conflicting live contents are backed up by content hash before migration.
    A subsequent startup with an old DESC path cannot undo later edits.
    """
    source, root = source.resolve(), root.resolve()
    target = root / SCHEMA_FOLDER
    if not source.is_dir():
        raise FileNotFoundError(source)
    if source == target.resolve():
        return {'imported': 0, 'backups': []}
    with SCHEMA_LOCK:
        marker = root / IMPORTS
        imports = read_map(marker)
        key = os.path.normcase(str(source))
        if key in imports:
            return {'imported': 0, 'backups': []}
        target.mkdir(parents=True, exist_ok=True)
        count, backups = 0, []
        for path in schema_files(source):
            if not allow_invalid and not is_schema(path):
                continue
            data = path.read_bytes()
            destination = target / path.name
            if destination.exists():
                previous = destination.read_bytes()
                if previous == data:
                    continue
                # The previous configured schema takes precedence on first migration.
                # Store displaced files outside the scanned schema folder.
                backup = root / 'forge-schema-backups' / digest(previous) / destination.name
                if not backup.exists():
                    write_checked(backup, previous)
                backups.append(str(backup))
            write_checked(destination, data)
            # Keep the shipped hash, if any, so installer recognizes modified content.
            count += 1
        imports[key] = True
        save_map(marker, imports)
        return {'imported': count, 'backups': backups}


def migrate_runtime_data(root):
    """Keep existing preferences; never resurrect old data after migration."""
    for name in RUNTIME_DIRECTORIES:
        (root / name).mkdir(parents=True, exist_ok=True)
    marker = root / DATA_MIGRATION
    if marker.is_file():
        return
    local = os.environ.get('LOCALAPPDATA')
    if not local:
        return
    legacy = Path(local) / 'JazzyScripts' / 'img2img helper'
    if legacy.resolve() == root.resolve():
        return
    for name in PERSISTENT_DATA:
        source, target = legacy / name, root / name
        if source.is_file() and not target.exists():
            copy_checked(source, target)
            print(f'Preserved runtime data: {name}')
    # Old logs, transient startup status, cache and generated images are not
    # runtime preferences. Leave them untouched, and rebuild caches on demand.
    save_map(marker, {'completed': True})


def restore_legacy_venv(root):
    legacy = root.parent / 'venv.legacy'
    if not legacy.is_dir():
        return
    for name in (*PERSISTENT_DATA, MANIFEST, IMPORTS, DATA_MIGRATION, 'img2img-api.log'):
        source = legacy / name
        if source.is_file():
            copy_checked(source, root / name)
    for name in (SCHEMA_FOLDER, 'forge-schema-backups'):
        folder = legacy / name
        if folder.is_dir():
            for source in folder.rglob('*'):
                if source.is_file():
                    relative_path = source.relative_to(legacy)
                    copy_checked(source, root / relative_path)
    print(f'Preserved Forge schemas and runtime preferences from: {legacy}')


def install(payload, root, installer):
    for name in FILES + SUPPORT_FILES:
        if not (payload / name).is_file():
            raise FileNotFoundError(payload / name)
    root.mkdir(parents=True, exist_ok=True)
    restore_legacy_venv(root)
    install_defaults(payload, root)
    migrate_runtime_data(root)
    for name in FILES + SUPPORT_FILES:
        copy_checked(payload / name, root / name)
    copy_checked(installer, root / 'install_runtime.bat')
    for source in (payload / 'README.md', payload.parent / 'README.md'):
        if source.is_file():
            copy_checked(source, root / 'README.md')
            break
    print(f'Runtime code installed: {root}')


def self_test(root):
    for name in FILES:
        path = root / name
        compile(path.read_bytes(), str(path), 'exec')
    for name in SUPPORT_FILES:
        if not (root / name).is_file():
            raise FileNotFoundError(root / name)
    folder = root / SCHEMA_FOLDER
    if not folder.is_dir() or not schema_files(folder):
        raise ValueError(f'No Forge schemas found: {folder}')
    for name in RUNTIME_DIRECTORIES:
        if not (root / name).is_dir():
            raise FileNotFoundError(root / name)
    # Customized or even malformed user JSON should not prevent a Python update.
    # The server's existing validator reports invalid schemas in Photoshop.
    print('OK - runtime sources and Forge schema folder')


if __name__ == '__main__':
    try:
        if len(sys.argv) == 3 and sys.argv[1] == '--self-test':
            self_test(Path(sys.argv[2]))
        elif len(sys.argv) == 4:
            install(*(Path(value) for value in sys.argv[1:]))
        else:
            raise ValueError('Expected payload, venv and installer paths.')
    except Exception as exc:
        print(f'[ERROR] {exc}', file=sys.stderr)
        raise SystemExit(1)
