#!/usr/bin/env python3
"""Model-free platform, CLI, skill, scratch and policy readiness report.

Inspects the local host without making model calls, changing user settings,
reading credential contents or creating state directories. Separates
advertised, observed, qualified and blocked status per provider, role and
workflow.

Exit codes:
  0: Normal report emitted (including partial scratch diagnostics where an
     individual path or temp directory is unavailable).
  1: Required external dependency (`agent-check`) is missing or dangling; a
     minimal parseable report with install guidance is emitted.
"""
import argparse
import hashlib
import json
import locale
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

AGENT_CHECK_LINK = REPO / 'agent-check'


def _agent_check_probe(link=AGENT_CHECK_LINK):
    try:
        resolved = link.resolve()
        available = (resolved / 'lib' / 'check_env.py').is_file()
        return available, str(resolved) if resolved.exists() else None
    except (OSError, RuntimeError):
        return False, None


AGENT_CHECK_AVAILABLE, _AGENT_CHECK_RESOLVED = _agent_check_probe()
if AGENT_CHECK_AVAILABLE:
    from consensus_core import (  # noqa: E402
        agent_check, agy_qualifications, antigravity, config, engine, platform_policy,
    )
    import check_env  # noqa: E402

CLI_BINARIES = {
    'claude': 'claude',
    'codex': 'codex',
    'antigravity': 'agy',
    'grok': 'grok',
}

ADVERTISED_FLAG_TOKENS = {
    'claude': ('--permission-mode', '--settings', '--tools', '--allowedTools', '--json-schema', '--strict-mcp-config'),
    'codex': ('sandbox', 'exec', 'review', '--output-schema', '--ignore-user-config', '--ignore-rules'),
    'antigravity': ('--sandbox', '--agent', '--conversation', '--settings', '--json-schema', '--gemini_dir', '--app_data_dir'),
    'grok': ('--sandbox', '--tools', '--disallowed-tools', '--deny', '--always-approve', 'inspect'),
}

DRIVER_MARKERS = (('claude', 'CLAUDECODE'), ('codex', 'CODEX_THREAD_ID'), ('grok', 'GROK_SESSION_ID'))
NESTED_SANDBOX_ENV = ('SANDBOX_EXEC', 'APP_SANDBOX_CONTAINER_ID', 'TERMUX_VERSION', 'PREFIX', 'CODEX_SANDBOX')


def _missing_agent_check_report(link=AGENT_CHECK_LINK):
    install_guidance = (
        f'agent-check is missing at {link}: clone it (default: beside this checkout) and run '
        f'python3 -B {REPO / "tools/install.py"} (AGENT_CHECK_ROOT names another checkout)'
    )
    sys_plat = sys.platform
    plat = ('android' if sys_plat == 'android' or hasattr(sys, 'getandroidapilevel')
            else 'darwin' if sys_plat == 'darwin'
            else 'linux' if sys_plat.startswith('linux') else sys_plat)
    return {
        'format': 1,
        'model_calls': 0,
        'settings_modified': False,
        'prerequisites_missing': ['agent-check'],
        'install_guidance': install_guidance,
        'host': {
            'platform': plat,
            'sys_platform': sys_plat,
            'os_release': platform.release(),
            'machine': platform.machine(),
            'mac_version': platform.mac_ver()[0] if plat == 'darwin' else None,
            'python': {
                'executable': sys.executable,
                'resolved': str(Path(sys.executable).resolve()),
                'version': platform.python_version(),
            },
            'agent_check': {
                'link': str(link),
                'resolved': _AGENT_CHECK_RESOLVED,
                'available': False,
                'lib_helpers': [],
                'guidance_template': None,
            },
        },
        'clis': {},
        'skill_discovery': {},
        'launch_context': {},
        'scratch': {},
        'agy_qualification': {'read_only': None, 'verified': {}},
        'workflows': {'driver': {}, 'counterpart': {}},
    }


def _run_readonly(argv, *, timeout=10, env=None):
    """Run a bounded model-free inspection command (--version, --help, xcode-select)."""
    try:
        completed = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            encoding='utf-8', errors='replace',
            timeout=timeout, env=env, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, '', str(error)
    return completed.returncode, completed.stdout, completed.stderr


def _regular_file_error(path):
    """Return None if path strictly resolves to a regular file, else a clear error message."""
    try:
        info = os.stat(path)
    except OSError as error:
        return str(error)
    if not stat.S_ISREG(info.st_mode):
        return f'launcher is not a regular file: {path}'
    return None


def _read_regular_file(path, reader):
    """Open a verified regular file nonblocking, fstat before reading, and always close."""
    if _regular_file_error(path) is not None:
        return None
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        with os.fdopen(fd, 'rb', closefd=True) as handle:
            fd = None
            return reader(handle)
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _file_sha256(path):
    return _read_regular_file(path, lambda handle: hashlib.file_digest(handle, 'sha256').hexdigest())


def _is_elf(path):
    return _read_regular_file(path, lambda handle: handle.read(4) == b'\x7fELF')


def _process_observation_status(plat):
    if plat in ('linux', 'android'):
        return {'available': Path('/proc/self/stat').exists(), 'backend': 'procfs'}
    if plat == 'darwin':
        try:
            from tests import procfs  # Optional: tools/ may run outside tests/.
            return {'available': bool(procfs.supported()), 'backend': 'darwin-libproc-sysctl'}
        except ImportError:
            return {'available': Path('/usr/lib/libproc.dylib').exists(), 'backend': 'darwin-libproc-sysctl'}
    return {'available': False, 'backend': 'none'}


def _safe_canonical(path):
    """Return (canonical_str, None) or (None, error_str) on path inspection errors."""
    try:
        return str(platform_policy.canonical_path(path)), None
    except (OSError, RuntimeError, ValueError) as error:
        return None, str(error)


def inspect_host(env=None, *, plat=None):
    env = os.environ if env is None else env
    plat = platform_policy.platform_kind() if plat is None else plat
    git_path = shutil.which('git', path=env.get('PATH'))
    git_version, is_apple_git = None, False
    if git_path:
        code, out, _ = _run_readonly([git_path, '--version'], env=env)
        if code == 0 and out.strip():
            git_version = out.strip().splitlines()[0]
            is_apple_git = 'apple git' in git_version.lower()

    homebrew = []
    for candidate in ('/opt/homebrew', '/usr/local/Homebrew'):
        if Path(candidate).is_dir():
            homebrew.append(candidate)

    xcode_clt = None
    if plat == 'darwin':
        clt_dir = Path('/Library/Developer/CommandLineTools')
        xcode_select = shutil.which('xcode-select', path=env.get('PATH'))
        selected = None
        if xcode_select:
            code, out, _ = _run_readonly([xcode_select, '-p'], env=env)
            if code == 0 and out.strip():
                selected = out.strip()
        xcode_clt = {'command_line_tools_dir': clt_dir.is_dir(), 'selected_path': selected}

    fs_enc = sys.getfilesystemencoding() or ''
    pref_enc = locale.getpreferredencoding(False) or ''
    locale_vars = {key: env.get(key) for key in ('LANG', 'LC_ALL', 'LC_CTYPE') if env.get(key)}
    utf8_ready = (fs_enc.lower().replace('-', '') == 'utf8'
                  and pref_enc.lower().replace('-', '') == 'utf8')

    lib_files = sorted(f'lib/{p.name}' for p in agent_check.LIB.glob('*.py')) if agent_check.LIB.is_dir() else []
    guidance_present = check_env.GUIDANCE_TEMPLATE.is_file()
    python_resolved, python_error = _safe_canonical(sys.executable)
    git_resolved, git_error = _safe_canonical(git_path) if git_path else (None, None)

    return {
        'platform': plat,
        'sys_platform': sys.platform,
        'os_release': platform.release(),
        'machine': platform.machine(),
        'mac_version': platform.mac_ver()[0] if plat == 'darwin' else None,
        'python': {
            'executable': sys.executable,
            'resolved': python_resolved,
            'error': python_error,
            'version': platform.python_version(),
        },
        'git': {
            'found': bool(git_path),
            'path': git_path,
            'resolved': git_resolved,
            'error': git_error,
            'version': git_version,
            'is_apple_git': is_apple_git,
        },
        'homebrew_prefixes': homebrew,
        'xcode_clt': xcode_clt,
        'locale': {
            'vars': locale_vars,
            'filesystem_encoding': fs_enc,
            'preferred_encoding': pref_enc,
            'utf8_ready': utf8_ready,
        },
        'agent_check': {
            'link': str(agent_check.LINK),
            'resolved': str(agent_check.LINK.resolve()),
            'available': (agent_check.LIB / 'check_env.py').is_file(),
            'lib_helpers': lib_files,
            'guidance_template': 'check-guidance.md.in' if guidance_present else None,
        },
        'process_observation': _process_observation_status(plat),
        'android_guidance_applicable': platform_policy.android_guidance_applicable(plat),
    }


def _probe_env(provider, env):
    """Copy caller env and suppress background self-updates only for agy and grok probes."""
    copied = dict(env)
    if provider == 'antigravity':
        copied.update(antigravity.AGY_AUTO_UPDATE_ENV)
    elif provider == 'grok':
        copied['GROK_DISABLE_AUTOUPDATER'] = config.GROK_ISOLATION['GROK_DISABLE_AUTOUPDATER']
    return copied


def _verify_agy_identity(path_env, initial_resolved, initial_sha, stage):
    """Re-select agy from PATH and verify it is the same regular file with unchanged SHA-256."""
    selected = shutil.which(CLI_BINARIES['antigravity'], path=path_env)
    if not selected:
        return f'agy disappeared from PATH during {stage} probe'
    try:
        current = platform_policy.canonical_path(selected, strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        return f'agy could not be resolved after {stage} probe: {error}'
    if reg_err := _regular_file_error(current):
        return f'agy is no longer a regular file after {stage} probe ({reg_err})'
    try:
        same = platform_policy.same_location(current, initial_resolved)
    except (OSError, RuntimeError, ValueError) as error:
        return f'cannot verify agy location after {stage} probe: {error}'
    if not same:
        return f'agy PATH selection changed during {stage} probe ({initial_resolved} -> {current})'
    digest = _file_sha256(current)
    if not digest:
        return f'agy executable became unreadable during {stage} probe: {current}'
    if digest != initial_sha:
        return f'agy executable digest changed during {stage} probe'
    return None


def _invalidate_agy_probe(record, reason):
    record['probe_error'] = reason
    record['resolved'] = None
    record['version'] = None
    record['sha256'] = None
    record['advertised_flags'] = []
    return record


def inspect_cli(provider, *, env=None, plat=None, probe_cli=True):
    env = os.environ if env is None else env
    plat = platform_policy.platform_kind() if plat is None else plat
    binary = CLI_BINARIES[provider]
    found = shutil.which(binary, path=env.get('PATH'))
    record = {
        'binary': binary,
        'found': bool(found),
        'path': found,
        'resolved': None,
        'version': None,
        'sha256': None,
        'advertised_flags': [],
        'probe_error': None,
    }
    if not found:
        return record
    try:
        resolved = platform_policy.canonical_path(found, strict=True)
        record['resolved'] = str(resolved)
    except (OSError, RuntimeError, ValueError) as error:
        record['probe_error'] = str(error)
        if provider == 'grok' and plat == 'android':
            record['elf_binary'] = None
            record['launcher_blocked_reason'] = (
                f'Android grok launcher could not be resolved ({error}); guarded wrapper required'
            )
        else:
            record['launcher_blocked_reason'] = f'launcher could not be resolved: {error}'
        return record
    if reg_err := _regular_file_error(resolved):
        record['probe_error'] = reg_err
        if provider == 'grok' and plat == 'android':
            record['elf_binary'] = None
            record['launcher_blocked_reason'] = (
                f'Android grok {reg_err}; guarded wrapper required'
            )
        else:
            record['launcher_blocked_reason'] = reg_err
        return record
    # On Android, classify the resolved Grok launcher BEFORE any --version/--help subprocess.
    if provider == 'grok' and plat == 'android':
        elf = _is_elf(resolved)
        record['elf_binary'] = elf
        if elf is True:
            record['launcher_blocked_reason'] = (
                'Android direct ELF grok binary is refused; guarded wrapper required'
            )
            return record
        if elf is None:
            record['launcher_blocked_reason'] = (
                'Android grok launcher could not be inspected; guarded wrapper required'
            )
            return record
    record['sha256'] = _file_sha256(resolved)
    if not probe_cli:
        return record
    if provider == 'antigravity' and not record['sha256']:
        return _invalidate_agy_probe(record, f'cannot read agy executable digest before probing: {resolved}')
    initial_sha = record['sha256']
    probe_env = _probe_env(provider, env)
    # Model-free --version and --help inspection only; never modifies settings.
    code, out, err = _run_readonly([str(resolved), '--version'], env=probe_env)
    if code == 0 and out.strip():
        if provider == 'antigravity':
            parsed = antigravity.parse_agy_version(out)
            if parsed is not None:
                record['version'] = parsed
            else:
                record['probe_error'] = f'cannot read the agy version: {out.strip()[:200]!r}'
        else:
            record['version'] = out.strip().splitlines()[0]
    else:
        record['probe_error'] = (err.strip() or out.strip() or f'exit {code}')[:200]
    if provider == 'antigravity':
        if identity_err := _verify_agy_identity(env.get('PATH'), resolved, initial_sha, '--version'):
            return _invalidate_agy_probe(record, identity_err)
    help_code, help_out, help_err = _run_readonly([str(resolved), '--help'], env=probe_env)
    help_text = (help_out or '') + '\n' + (help_err or '')
    if help_code == 0 or help_text.strip():
        record['advertised_flags'] = [tok for tok in ADVERTISED_FLAG_TOKENS[provider] if tok in help_text]
    if provider == 'antigravity':
        if identity_err := _verify_agy_identity(env.get('PATH'), resolved, initial_sha, '--help'):
            return _invalidate_agy_probe(record, identity_err)
    return record


def _classify_skill_link(target, checkout):
    raw_link = None
    try:
        if not os.path.lexists(target):
            return {'path': str(target), 'status': 'absent', 'target': None, 'resolves_to_checkout': False}
        if not target.is_symlink():
            return {'path': str(target), 'status': 'non-link', 'target': None, 'resolves_to_checkout': False}
        raw_link = os.readlink(target)
        if not target.exists():
            return {'path': str(target), 'status': 'dangling', 'target': raw_link, 'resolves_to_checkout': False}
        matches = platform_policy.same_location(target, checkout)
        resolved = str(platform_policy.canonical_path(target))
    except (OSError, RuntimeError, ValueError) as error:
        return {
            'path': str(target), 'status': 'error', 'target': raw_link,
            'error': str(error), 'resolves_to_checkout': False,
        }
    return {
        'path': str(target),
        'status': 'linked-to-checkout' if matches else 'linked-elsewhere',
        'target': raw_link,
        'resolved': resolved,
        'resolves_to_checkout': matches,
    }


def _skill_link_error(target, error):
    return {'path': str(target), 'status': 'error', 'target': None, 'error': error, 'resolves_to_checkout': False}


def inspect_skills(home, checkout=REPO):
    home = Path(home)
    checkout_resolved, checkout_error = _safe_canonical(checkout)
    plugin_root = home / '.gemini/config/plugins/agent-config'
    plugin_json = plugin_root / 'plugin.json'
    try:
        grok_home_present = (home / '.grok').is_dir()
    except OSError:
        grok_home_present = False
    try:
        plugin_json_present = plugin_json.is_file()
    except OSError:
        plugin_json_present = False
    if checkout_error is not None:
        return {
            'checkout': str(checkout),
            'error': checkout_error,
            'claude': _skill_link_error(home / '.claude/skills/consensus', checkout_error),
            'codex': _skill_link_error(home / '.agents/skills/consensus', checkout_error),
            'grok': {
                'home_present': grok_home_present,
                **_skill_link_error(home / '.grok/skills/consensus', checkout_error),
            },
            'antigravity_plugin': {
                'plugin_dir': str(plugin_root),
                'plugin_json_present': plugin_json_present,
                **_skill_link_error(plugin_root / 'skills/consensus', checkout_error),
            },
        }
    canonical_checkout = Path(checkout_resolved)
    return {
        'checkout': checkout_resolved,
        'claude': _classify_skill_link(home / '.claude/skills/consensus', canonical_checkout),
        'codex': _classify_skill_link(home / '.agents/skills/consensus', canonical_checkout),
        'grok': {
            'home_present': grok_home_present,
            **_classify_skill_link(home / '.grok/skills/consensus', canonical_checkout),
        },
        'antigravity_plugin': {
            'plugin_dir': str(plugin_root),
            'plugin_json_present': plugin_json_present,
            **_classify_skill_link(plugin_root / 'skills/consensus', canonical_checkout),
        },
    }


def inspect_launch_context(home, env=None):
    env = os.environ if env is None else env
    home = Path(home)
    present_markers = [name for name, var in DRIVER_MARKERS if env.get(var)]
    detected = present_markers[0] if len(present_markers) == 1 else None
    counterpart_guard = env.get('CONSENSUS_COUNTERPART') or None
    nested = sorted(key for key in NESTED_SANDBOX_ENV if env.get(key))
    logins = {
        'claude': (home / '.claude').is_dir(),
        'codex': (home / '.codex').is_dir(),
        'antigravity': (home / '.gemini/antigravity-cli').is_dir(),
        'grok': (home / '.grok').is_dir(),
    }
    overrides = {
        var: env[var]
        for var in (*config.MODEL_ENV.values(), *config.EFFORT_ENV.values())
        if env.get(var)
    }
    return {
        'driver_markers_present': present_markers,
        'detected_driver': detected,
        'driver_inference_ambiguous': len(present_markers) > 1,
        'consensus_counterpart_guard': counterpart_guard,
        'nested_context_env_keys': nested,
        'login_directories_present': logins,
        'model_and_effort_overrides': overrides,
    }


def inspect_scratch(home, env=None, repo=None):
    env = os.environ if env is None else env
    home_raw = Path(home)
    try:
        home_resolved = platform_policy.canonical_path(home_raw)
        home_info = {
            'available': True,
            'raw': str(home_raw),
            'canonical': str(home_resolved),
            'symlinked': str(home_raw) != str(home_raw.resolve()),
            'error': None,
        }
    except (OSError, RuntimeError, ValueError) as error:
        home_info = {
            'available': False,
            'raw': str(home_raw),
            'canonical': None,
            'symlinked': None,
            'error': str(error),
        }

    state_home = Path(env.get('XDG_STATE_HOME') or home_raw / '.local/state')
    state_root = state_home / 'agent-config/consensus'
    try:
        state_resolved = platform_policy.canonical_path(state_root)
        state_anchor, state_tail, state_stat = platform_policy.existing_anchor(state_resolved)
        label = 'state root' if not state_tail else 'state root parent'
        if not stat.S_ISDIR(state_stat.st_mode):
            raise NotADirectoryError(f'{label} is not a directory: {state_anchor}')
        if not os.access(state_anchor, os.W_OK | os.X_OK):
            raise PermissionError(f'cannot create runs under {state_anchor}: not writable or searchable')
        state_info = {
            'available': True,
            'raw': str(state_root),
            'canonical': str(state_resolved),
            'exists': state_root.exists(),
            'case_insensitive': platform_policy.volume_case_insensitive(state_anchor),
            'error': None,
        }
    except (OSError, RuntimeError, ValueError) as error:
        state_info = {
            'available': False,
            'raw': str(state_root),
            'canonical': None,
            'exists': None,
            'case_insensitive': None,
            'error': str(error),
        }

    tmpdir_value = env.get('TMPDIR')
    tmpdir_error = None
    if not tmpdir_value:
        try:
            tmpdir_value = tempfile.gettempdir()
        except (OSError, RuntimeError, ValueError) as error:
            tmpdir_error = str(error)
    if tmpdir_error is not None:
        tmpdir_info = {
            'available': False,
            'raw': None,
            'canonical': None,
            'symlinked': None,
            'private_alias': None,
            'case_insensitive': None,
            'error': tmpdir_error,
        }
    else:
        tmpdir_raw = Path(tmpdir_value)
        try:
            tmpdir_resolved = platform_policy.canonical_path(tmpdir_raw, strict=True)
            if not tmpdir_resolved.is_dir():
                raise NotADirectoryError(f'TMPDIR is not a directory: {tmpdir_raw}')
            if not os.access(tmpdir_resolved, os.W_OK | os.X_OK):
                raise PermissionError(
                    f'TMPDIR is not writable or searchable: {tmpdir_raw} '
                    '(runtime may fall back to another temporary directory)'
                )
            tmpdir_info = {
                'available': True,
                'raw': str(tmpdir_raw),
                'canonical': str(tmpdir_resolved),
                'symlinked': str(tmpdir_raw) != str(tmpdir_raw.resolve(strict=True)),
                'private_alias': (str(tmpdir_resolved).startswith('/private/')
                                  and not str(tmpdir_raw).startswith('/private/')),
                'case_insensitive': platform_policy.volume_case_insensitive(tmpdir_resolved),
                'error': None,
            }
        except (OSError, RuntimeError, ValueError) as error:
            tmpdir_info = {
                'available': False,
                'raw': str(tmpdir_raw),
                'canonical': None,
                'symlinked': None,
                'private_alias': None,
                'case_insensitive': None,
                'error': str(error),
            }

    checkout_info = None
    if repo is not None:
        repo_raw = Path(repo)
        try:
            repo_resolved = platform_policy.canonical_path(repo_raw, strict=True)
            if not repo_resolved.is_dir():
                raise NotADirectoryError(f'checkout path is not a directory: {repo_raw}')
            case_insensitive = platform_policy.volume_case_insensitive(repo_resolved)
        except (OSError, RuntimeError, ValueError) as error:
            checkout_info = {
                'available': False,
                'raw': str(repo_raw),
                'canonical': None,
                'case_insensitive': None,
                'state_overlaps_checkout': None,
                'error': str(error),
                'overlap_error': f'checkout unavailable: {error}',
            }
        else:
            if not state_info['available']:
                overlaps = None
                overlap_error = f'state_root unavailable: {state_info["error"]}'
            else:
                try:
                    overlaps = platform_policy.paths_overlap(state_root, repo_raw)
                    overlap_error = None
                except (OSError, RuntimeError, ValueError) as error:
                    overlaps = None
                    overlap_error = str(error)
            checkout_info = {
                'available': True,
                'raw': str(repo_raw),
                'canonical': str(repo_resolved),
                'case_insensitive': case_insensitive,
                'state_overlaps_checkout': overlaps,
                'error': None,
                'overlap_error': overlap_error,
            }

    return {
        'home': home_info,
        'state_root': state_info,
        'tmpdir': tmpdir_info,
        'checkout': checkout_info,
    }


def _agy_qualification_status(cli, plat):
    result = {'read_only': None, 'verified': {}}
    if not cli['found'] or cli.get('probe_error') or not cli['version'] or not cli['sha256']:
        return result
    agy = {'path': cli['resolved'] or cli['path'], 'version': cli['version'], 'sha256': cli['sha256']}
    result['read_only'] = agy_qualifications.read_only_provenance(agy)
    if plat in ('android', 'darwin'):
        try:
            runner = antigravity.verification_runner().identity()
        except Exception as error:
            result['runner_error'] = str(error)
            return result
        for scope in agy_qualifications.WORKFLOWS:
            try:
                prov = agy_qualifications.admit(agy, runner, scope)
                qualified = prov['source'] != agy_qualifications.UNQUALIFIED
                result['verified'][scope] = {'qualified': qualified, 'admitted': True,
                                             'provenance': prov if qualified else None}
            except Exception as error:
                result['verified'][scope] = {'qualified': False, 'reason': str(error)}
    return result


def inspect_workflows(clis, skills, *, plat=None):
    plat = platform_policy.platform_kind() if plat is None else plat
    agy_qual = _agy_qualification_status(clis['antigravity'], plat)
    workflows = {}

    # Driver role workflows; Antigravity modes derive from config.AGY_DRIVER_MODES.
    agy_driver_phases = platform_policy.agy_driver_phases()
    driver_specs = (
        ('claude', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('codex', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('grok', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('antigravity', agy_driver_phases),
    )
    workflows['driver'] = {}
    for provider, phases in driver_specs:
        cli = clis[provider]
        skill = skills['antigravity_plugin'] if provider == 'antigravity' else skills[provider]
        workflows['driver'][provider] = {}
        for phase in phases:
            policy = platform_policy.provider_policy(provider, phase, role='driver', platform_name=plat)
            advertised = list(cli['advertised_flags'])
            observed = []
            blocked = []
            if cli['found']:
                observed.append(f'cli:{cli["binary"]}={cli["version"] or "unknown"}')
            if skill.get('resolves_to_checkout'):
                observed.append('skill-linked-to-checkout')
            needs_agy_cli = provider == 'antigravity' and phase in platform_policy.AGY_DRIVER_DISCOVERY_PHASES
            if not policy['supported']:
                blocked.append(policy['blocked_reason'])
            elif provider != 'antigravity' and cli.get('launcher_blocked_reason'):
                blocked.append(cli['launcher_blocked_reason'])
            elif needs_agy_cli and cli.get('launcher_blocked_reason'):
                blocked.append(cli['launcher_blocked_reason'])
            elif needs_agy_cli and cli['found'] and cli.get('probe_error'):
                blocked.append(cli['probe_error'])
            elif provider == 'grok' and plat == 'android' and cli.get('elf_binary') is True:
                blocked.append('Android direct ELF grok binary is refused; guarded wrapper required')
            elif (provider != 'antigravity' or needs_agy_cli) and not cli['found']:
                blocked.append(f'{cli["binary"]} not found on PATH')
            # Antigravity outer driver needs headless agy only for discovery phases (review, respond-discover).
            if needs_agy_cli and cli['found'] and not agy_qual['read_only'] and not blocked:
                observed.append('read-only-isolation-unverified')
            blocked = list(dict.fromkeys(reason for reason in blocked if reason))
            status = 'blocked' if blocked else ('observed' if observed else 'advertised')
            workflows['driver'][provider][phase] = {
                'status': status,
                'advertised': advertised,
                'observed': observed,
                'qualified': False,
                'blocked_reasons': blocked,
                'policy': policy,
            }

    # Counterpart role workflows.
    counterpart_specs = (
        ('claude', (('plan', False, False), ('debug', False, False), ('review', False, False),
                    ('review-verify', True, False), ('respond', True, False), ('respond-discover', True, False))),
        ('codex', (('plan', False, False), ('debug', False, False), ('review', False, False),
                   ('review-verify', True, False), ('respond', True, False), ('respond-discover', True, False))),
        ('grok', (('plan', False, False), ('debug', False, False), ('review', False, False),
                  ('review-verify', True, False), ('respond', True, False), ('respond-discover', True, False))),
        ('antigravity', (('plan', False, False), ('debug', False, False), ('review', False, False),
                         ('respond-static', False, True), ('review-verify', True, False),
                         ('respond', True, False), ('respond-discover', True, False))),
    )
    workflows['counterpart'] = {}
    for provider, specs in counterpart_specs:
        cli = clis[provider]
        workflows['counterpart'][provider] = {}
        for name, verify, static_only in specs:
            # Report the most permissive phase for multi-phase Claude/Grok workflows:
            # plain Claude review runs /code-review (native-review allowlist), and verified
            # Claude/Grok respond runs shell-capable assess/ask/review turns.
            claude_native_review = provider == 'claude' and name == 'review' and not verify
            most_permissive = provider in ('claude', 'grok') and verify and name in ('respond', 'respond-discover')
            if claude_native_review:
                phase = 'native-review'
            elif most_permissive:
                phase = 'assess'
            else:
                phase = 'respond' if name.startswith('respond') else 'review' if name.startswith('review') else name
            policy = platform_policy.provider_policy(
                provider, phase, role='counterpart', platform_name=plat, verify=verify, static_only=static_only)
            if claude_native_review:
                policy = {
                    **policy,
                    'policy_scope': 'most-permissive-phase',
                    'notes': [
                        *policy['notes'],
                        'Policy reflects the blind /code-review turn (Agent plus git and ls Bash allowlist); '
                        'discussion turns use read-only tools.',
                    ],
                }
            elif most_permissive:
                if name == 'respond-discover' and provider == 'claude':
                    scope_note = (
                        'Policy reflects the most permissive phase (assess/ask/review); '
                        'blind discovery review uses the native-review allowlist (Agent, git and ls Bash).'
                    )
                elif name == 'respond-discover':
                    scope_note = (
                        'Policy reflects the most permissive phase (assess/ask/review); '
                        'discovery turns remain read-only.'
                    )
                else:
                    scope_note = 'Policy reflects the most permissive phase (assess/ask/review).'
                policy = {
                    **policy,
                    'policy_scope': 'most-permissive-phase',
                    'notes': [*policy['notes'], scope_note],
                }
            advertised = list(cli['advertised_flags'])
            observed = []
            blocked = []
            qualified = False
            qualification = None
            if cli['found']:
                observed.append(f'cli:{cli["binary"]}={cli["version"] or "unknown"}')
            else:
                blocked.append(f'{cli["binary"]} not found on PATH')
            if cli.get('launcher_blocked_reason'):
                blocked.append(cli['launcher_blocked_reason'])
            elif provider == 'grok' and plat == 'android' and cli.get('elf_binary') is True:
                blocked.append('Android direct ELF grok binary is refused; guarded wrapper required')
            if not policy['supported']:
                blocked.append(policy['blocked_reason'])
            if provider == 'antigravity':
                if cli['found'] and cli.get('probe_error'):
                    blocked.append(cli['probe_error'])
                if verify:
                    scope = 'review' if name == 'review-verify' else name
                    entry = agy_qual['verified'].get(scope)
                    if plat in ('android', 'darwin') and policy['supported']:
                        if entry and entry.get('qualified'):
                            qualified = True
                            qualification = entry['provenance']
                        elif entry and entry.get('admitted'):
                            observed.append('verified-workflow-unqualified')
                        else:
                            blocked.append((entry or {}).get('reason') or agy_qual.get('runner_error')
                                           or policy['blocked_reason'])
                else:
                    if agy_qual['read_only']:
                        qualified = True
                        qualification = agy_qual['read_only']
                    elif cli['found']:
                        observed.append('read-only-isolation-unverified')
            blocked = list(dict.fromkeys(reason for reason in blocked if reason))
            if blocked:
                status = 'blocked'
            elif qualified:
                status = 'qualified'
            elif observed:
                status = 'observed'
            else:
                status = 'advertised'
            workflows['counterpart'][provider][name] = {
                'status': status,
                'advertised': advertised,
                'observed': observed,
                'qualified': qualified,
                'qualification': qualification,
                'blocked_reasons': blocked,
                'policy': policy,
            }
    return workflows, agy_qual


def collect_report(*, env=None, home=None, repo=None, plat=None, probe_cli=True, checkout=REPO):
    if not AGENT_CHECK_AVAILABLE:
        return _missing_agent_check_report()
    env = os.environ if env is None else env
    home = Path(home or env.get('HOME') or Path.home())
    plat = platform_policy.platform_kind() if plat is None else plat
    if repo is None:
        try:
            repo = engine.checkout_root()
        except Exception:
            repo = None
    host = inspect_host(env=env, plat=plat)
    clis = {provider: inspect_cli(provider, env=env, plat=plat, probe_cli=probe_cli)
            for provider in config.PROVIDERS}
    skills = inspect_skills(home, checkout=checkout)
    launch_context = inspect_launch_context(home, env=env)
    scratch = inspect_scratch(home, env=env, repo=repo)
    workflows, agy_qualification = inspect_workflows(clis, skills, plat=plat)
    return {
        'format': 1,
        'model_calls': 0,
        'settings_modified': False,
        'host': host,
        'clis': clis,
        'skill_discovery': skills,
        'launch_context': launch_context,
        'scratch': scratch,
        'agy_qualification': agy_qualification,
        'workflows': workflows,
    }


def format_summary(report):
    host = report['host']
    lines = [
        f'Platform: {host["platform"]} ({host["sys_platform"]} {host["os_release"]}, {host["machine"]})'
        + (f', macOS {host["mac_version"]}' if host.get('mac_version') else ''),
        f'Python: {host["python"]["version"]} ({host["python"]["resolved"] or host["python"]["executable"]})',
    ]
    if report.get('prerequisites_missing'):
        lines.append('Prerequisites missing: ' + ', '.join(report['prerequisites_missing']))
        if report.get('install_guidance'):
            lines.append('Install: ' + report['install_guidance'])
        return '\n'.join(lines)
    lines.extend([
        f'Git: {host["git"]["version"] or "missing"}'
        + (' [Apple Git]' if host['git'].get('is_apple_git') else ''),
        f'UTF-8 locale ready: {host["locale"]["utf8_ready"]} '
        f'(fs={host["locale"]["filesystem_encoding"]}, pref={host["locale"]["preferred_encoding"]})',
        f'Process observation: {host["process_observation"]["available"]} ({host["process_observation"]["backend"]})',
        'CLIs:',
    ])
    for provider, cli in report['clis'].items():
        if cli['found']:
            flags = ', '.join(cli['advertised_flags']) or 'none probed'
            note = f' [blocked: {cli["launcher_blocked_reason"]}]' if cli.get('launcher_blocked_reason') else ''
            lines.append(f'  - {provider} ({cli["binary"]}): {cli["version"] or "unknown"} '
                         f'[advertised: {flags}]{note}')
        else:
            lines.append(f'  - {provider} ({cli["binary"]}): missing')
    scratch_errors = []
    for section, info in (report.get('scratch') or {}).items():
        if isinstance(info, dict):
            if info.get('error'):
                scratch_errors.append(f'{section}: {info["error"]}')
            if info.get('overlap_error') and info['overlap_error'] != f'checkout unavailable: {info.get("error")}':
                scratch_errors.append(f'{section} overlap: {info["overlap_error"]}')
    if scratch_errors:
        lines.append('Scratch diagnostics:')
        lines.extend(f'  - {item}' for item in scratch_errors)
    lines.append('Workflows (status distinguishes advertised / observed / qualified / blocked):')
    for role in ('driver', 'counterpart'):
        for provider, entries in report['workflows'][role].items():
            summary = ', '.join(f'{wf}={info["status"]}' for wf, info in entries.items())
            lines.append(f'  - {role}/{provider}: {summary}')
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--json', action='store_true', dest='as_json', help='print structured JSON report')
    parser.add_argument('--repo', help='repository checkout to inspect for scratch/overlap checks')
    parser.add_argument('--no-cli-probe', action='store_true',
                        help='skip running --version/--help on discovered CLIs')
    args = parser.parse_args(argv)
    report = collect_report(repo=args.repo, probe_cli=not args.no_cli_probe)
    output = json.dumps(report, indent=2) if args.as_json else format_summary(report)
    try:
        print(output)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, 'encoding', None) or 'ascii'
        print(output.encode(encoding, errors='replace').decode(encoding))
    return 1 if report.get('prerequisites_missing') else 0


if __name__ == '__main__':
    sys.exit(main())
