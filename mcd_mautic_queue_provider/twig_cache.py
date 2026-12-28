"""Resolve and clear the dedicated Twig directory of a supported host install."""

from collections.abc import Mapping
from contextlib import ExitStack
import os
from pathlib import Path
import re
import stat

from mcd_agent.mautic_root_mapping import discover_root_mapping


OPERATION_ID = 'mautic-cache:twig'
TASK = 'cache-twig-clear'
_TARGET = 'MAUTIC_TWIG_CACHE_DIR'
_PROD_CACHE = re.compile(r"['\"]cache['\"]\s*=>\s*['\"]%env\(resolve:MAUTIC_TWIG_CACHE_DIR\)%['\"]")
_PHP_TOKEN = re.compile(r"\s+|//[^\n]*|\#[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|=>|.")
_LITERAL = re.compile(r"(['\"])([^'\"\\\x00]+)\1")
_MAX_CONFIG_BYTES = 128 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _config(path: Path) -> str:
    try:
        if path.resolve() != path or not path.is_file():
            raise ValueError('twig_cache_layout_unsupported')
        with path.open('rb') as handle:
            data = handle.read(_MAX_CONFIG_BYTES + 1)
        if len(data) > _MAX_CONFIG_BYTES:
            raise ValueError('twig_cache_layout_unsupported')
        return data.decode('utf-8')
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise ValueError('twig_cache_layout_unsupported') from exc


def _entry_exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _tmp_setting(local: str) -> str | None:
    tokens = [part for part in _PHP_TOKEN.findall(local)
              if not part.isspace() and not part.startswith(('//', '#', '/*'))]
    indexes = [index for index in range(len(tokens) - 1)
               if tokens[index] in {"'tmp_path'", '"tmp_path"'} and tokens[index + 1] == '=>']
    if not indexes:
        return None
    if len(indexes) == 1:
        literal = tokens[indexes[0] + 2:indexes[0] + 4]
        if len(literal) == 2 and literal[1] in {',', ')', ']'} and (match := _LITERAL.fullmatch(literal[0])):
            return match[2]
    raise ValueError('twig_cache_temp_path_invalid')


def cache_directory(root: str, runtime: str) -> Path:
    selected = Path(root)
    try:
        if runtime != 'host' or not selected.is_absolute() or selected == Path('/') or selected.resolve() != selected:
            raise ValueError('twig_cache_layout_unsupported')
        mapping = discover_root_mapping(root)
        project = Path(mapping['project_root'])
        application = project / mapping['application_root_relative']
        app_config = application / 'app/config'
        loader = _config(application / 'app/bundles/CoreBundle/Loader/EnvVars/TwigEnvVars.php')
        if (not _PROD_CACHE.search(_config(app_config / 'config_prod.php'))
                or _TARGET not in loader or "get('tmp_path')" not in loader or ".'/twig'" not in loader):
            raise ValueError('twig_cache_layout_unsupported')
        for directory in {project / 'config', app_config}:
            if any(_entry_exists(directory / name) for name in ('paths_local.php', 'config_override.php', 'config_local.php')):
                raise ValueError('twig_cache_config_override_unsupported')
        if _TARGET in os.environ:
            raise ValueError('twig_cache_config_override_unsupported')
        for name in ('.env', '.env.local', '.env.prod', '.env.prod.local', '.env.local.php'):
            for path in {project / name, application / name}:
                if _entry_exists(path) and _TARGET in _config(path):
                    raise ValueError('twig_cache_config_override_unsupported')
        configs = [path for path in {project / 'config/local.php', app_config / 'local.php'} if _entry_exists(path)]
        if len(configs) != 1:
            raise ValueError('twig_cache_layout_unsupported')
        local = _config(configs[0])
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise ValueError('twig_cache_layout_unsupported') from exc
    raw = _tmp_setting(local)
    if raw is None:
        defaults = _config(application / 'app/bundles/CoreBundle/Config/config.php')
        if _tmp_setting(defaults) != '%kernel.project_dir%/var/tmp':
            raise ValueError('twig_cache_layout_unsupported')
        raw = '%kernel.project_dir%/var/tmp'
    project_parameter = '%kernel.project_dir%'
    if raw.startswith(project_parameter + '/'):
        raw = str(project) + raw.removeprefix(project_parameter)
    if '%' in raw:
        raise ValueError('twig_cache_temp_path_invalid')
    temporary = Path(raw)
    target = temporary / 'twig'
    try:
        if (not temporary.is_absolute() or '..' in temporary.parts or temporary == project
                or not target.is_relative_to(project) or target.resolve() != target):
            raise ValueError('twig_cache_temp_path_invalid')
        for directory in (target, *target.parents):
            if directory == project:
                break
            if directory.exists() and not directory.is_dir():
                raise ValueError('twig_cache_temp_path_invalid')
    except (OSError, RuntimeError) as exc:
        raise ValueError('twig_cache_temp_path_invalid') from exc
    return target


def supports_instance(instance: Mapping) -> bool:
    try:
        cache_directory(instance['application_root'], instance['runtime'])
    except (ValueError, OSError):
        return False
    return True


def _clear_contents(fd: int, device: int) -> int:
    files = 0
    for name in os.listdir(fd):
        try:
            entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(entry.st_mode):
                os.unlink(name, dir_fd=fd)
                files += 1
                continue
            child = os.open(name, _DIR_FLAGS, dir_fd=fd)
            try:
                if os.fstat(child).st_dev != device:
                    raise ValueError('twig_cache_mounted_child_unsupported')
                files += _clear_contents(child, device)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=fd)
        except FileNotFoundError:
            # Twig may concurrently replace or drop a compiled entry.
            continue
    return files


def clear_twig_cache(root: str, runtime: str) -> int:
    target = cache_directory(root, runtime)
    with ExitStack() as stack:
        current = os.open(os.sep, _DIR_FLAGS)
        stack.callback(os.close, current)
        try:
            for part in target.parts[1:]:
                current = os.open(part, _DIR_FLAGS, dir_fd=current)
                stack.callback(os.close, current)
        except FileNotFoundError:
            return 0
        return _clear_contents(current, os.fstat(current).st_dev)
