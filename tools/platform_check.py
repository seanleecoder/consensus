#!/usr/bin/env python3
"""Model-free platform, CLI, skill, scratch and policy readiness report.

Inspects the local host without making model calls, changing user settings,
reading credential contents or creating state directories. Separates
advertised, observed, qualified and blocked status per provider, role and
workflow.
"""
import argparse
import hashlib
import json
import locale
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from consensus_core import (  # noqa: E402
    agent_check, agy_probes, agy_qualifications, config, engine, platform_policy,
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


def _run_readonly(argv, *, timeout=10, env=None):
    """Run a bounded model-free inspection command (--version, --help, xcode-select)."""
    try:
        completed = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, env=env, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, '', str(error)
    return completed.returncode, completed.stdout, completed.stderr


def _file_sha256(path):
    try:
        with Path(path).open('rb') as handle:
            return hashlib.file_digest(handle, 'sha256').hexdigest()
    except OSError:
        return None


def _is_elf(path):
    try:
        with Path(path).open('rb') as handle:
            return handle.read(4) == b'\x7fELF'
    except OSError:
        return None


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

    return {
        'platform': plat,
        'sys_platform': sys.platform,
        'os_release': platform.release(),
        'machine': platform.machine(),
        'mac_version': platform.mac_ver()[0] if plat == 'darwin' else None,
        'python': {
            'executable': sys.executable,
            'resolved': str(platform_policy.canonical_path(sys.executable)),
            'version': platform.python_version(),
        },
        'git': {
            'found': bool(git_path),
            'path': git_path,
            'resolved': str(platform_policy.canonical_path(git_path)) if git_path else None,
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
    except OSError as error:
        record['probe_error'] = str(error)
        return record
    record['sha256'] = _file_sha256(resolved)
    if provider == 'grok' and plat == 'android':
        record['elf_binary'] = _is_elf(found)
    if not probe_cli:
        return record
    # Model-free --version and --help inspection only; never modifies settings.
    code, out, err = _run_readonly([str(resolved), '--version'], env=env)
    if code == 0 and out.strip():
        record['version'] = out.strip().splitlines()[0]
    else:
        record['probe_error'] = (err.strip() or out.strip() or f'exit {code}')[:200]
    help_code, help_out, help_err = _run_readonly([str(resolved), '--help'], env=env)
    help_text = (help_out or '') + '\n' + (help_err or '')
    if help_code == 0 or help_text.strip():
        record['advertised_flags'] = [tok for tok in ADVERTISED_FLAG_TOKENS[provider] if tok in help_text]
    return record


def _classify_skill_link(target, checkout):
    if not os.path.lexists(target):
        return {'path': str(target), 'status': 'absent', 'target': None, 'resolves_to_checkout': False}
    if not target.is_symlink():
        return {'path': str(target), 'status': 'non-link', 'target': None, 'resolves_to_checkout': False}
    raw_link = os.readlink(target)
    if not target.exists():
        return {'path': str(target), 'status': 'dangling', 'target': raw_link, 'resolves_to_checkout': False}
    matches = platform_policy.same_location(target, checkout)
    return {
        'path': str(target),
        'status': 'linked-to-checkout' if matches else 'linked-elsewhere',
        'target': raw_link,
        'resolved': str(platform_policy.canonical_path(target)),
        'resolves_to_checkout': matches,
    }


def inspect_skills(home, checkout=REPO):
    home = Path(home)
    checkout = platform_policy.canonical_path(checkout)
    plugin_root = home / '.gemini/config/plugins/agent-config'
    plugin_json = plugin_root / 'plugin.json'
    return {
        'checkout': str(checkout),
        'claude': _classify_skill_link(home / '.claude/skills/consensus', checkout),
        'codex': _classify_skill_link(home / '.agents/skills/consensus', checkout),
        'grok': {
            'home_present': (home / '.grok').is_dir(),
            **_classify_skill_link(home / '.grok/skills/consensus', checkout),
        },
        'antigravity_plugin': {
            'plugin_dir': str(plugin_root),
            'plugin_json_present': plugin_json.is_file(),
            **_classify_skill_link(plugin_root / 'skills/consensus', checkout),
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
    home_resolved = platform_policy.canonical_path(home_raw)
    state_home = Path(env.get('XDG_STATE_HOME') or home_raw / '.local/state')
    state_root = state_home / 'agent-config/consensus'
    state_resolved = platform_policy.canonical_path(state_root)
    state_anchor, _, _ = platform_policy.existing_anchor(state_resolved)

    tmpdir_raw = Path(env.get('TMPDIR') or tempfile.gettempdir())
    tmpdir_resolved = platform_policy.canonical_path(tmpdir_raw)
    tmpdir_anchor, _, _ = platform_policy.existing_anchor(tmpdir_resolved)

    checkout_info = None
    if repo is not None:
        repo_raw = Path(repo)
        repo_resolved = platform_policy.canonical_path(repo_raw)
        overlaps = platform_policy.paths_overlap(state_root, repo_raw)
        checkout_info = {
            'raw': str(repo_raw),
            'canonical': str(repo_resolved),
            'case_insensitive': platform_policy.volume_case_insensitive(repo_resolved),
            'state_overlaps_checkout': overlaps,
        }

    return {
        'home': {
            'raw': str(home_raw),
            'canonical': str(home_resolved),
            'symlinked': str(home_raw) != str(home_raw.resolve()),
        },
        'state_root': {
            'raw': str(state_root),
            'canonical': str(state_resolved),
            'exists': state_root.exists(),
            'case_insensitive': platform_policy.volume_case_insensitive(state_anchor),
        },
        'tmpdir': {
            'raw': str(tmpdir_raw),
            'canonical': str(tmpdir_resolved),
            'symlinked': str(tmpdir_raw) != str(tmpdir_raw.resolve()),
            'private_alias': str(tmpdir_resolved).startswith('/private/') and not str(tmpdir_raw).startswith('/private/'),
            'case_insensitive': platform_policy.volume_case_insensitive(tmpdir_anchor),
        },
        'checkout': checkout_info,
    }


def _agy_qualification_status(cli, plat):
    result = {'read_only': None, 'verified': {}}
    if not cli['found'] or not cli['version'] or not cli['sha256']:
        return result
    agy = {'path': cli['resolved'] or cli['path'], 'version': cli['version'], 'sha256': cli['sha256']}
    result['read_only'] = agy_qualifications.read_only_provenance(agy)
    if plat == 'android':
        try:
            runner = agy_probes.identity()
        except Exception as error:
            result['runner_error'] = str(error)
            return result
        for scope in agy_qualifications.WORKFLOWS:
            try:
                prov = agy_qualifications.require_qualification(agy, runner, scope)
                result['verified'][scope] = {'qualified': True, 'provenance': prov}
            except Exception as error:
                result['verified'][scope] = {'qualified': False, 'reason': str(error)}
    return result


def inspect_workflows(clis, skills, *, plat=None):
    plat = platform_policy.platform_kind() if plat is None else plat
    agy_qual = _agy_qualification_status(clis['antigravity'], plat)
    workflows = {}

    # Driver role workflows.
    driver_specs = (
        ('claude', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('codex', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('grok', ('plan', 'debug', 'review', 'respond', 'respond-discover')),
        ('antigravity', ('plan', 'debug', 'respond-candidate-only', 'review', 'respond-discover')),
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
            if not policy['supported']:
                blocked.append(policy['blocked_reason'])
            elif provider == 'grok' and plat == 'android' and cli.get('elf_binary'):
                blocked.append('Android direct ELF grok binary is refused; guarded wrapper required')
            elif provider != 'antigravity' and not cli['found']:
                blocked.append(f'{cli["binary"]} not found on PATH')
            # Antigravity outer driver does not need headless agy on PATH for plan/debug/respond-candidate-only.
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
            phase = 'respond' if name.startswith('respond') else 'review' if name.startswith('review') else name
            policy = platform_policy.provider_policy(
                provider, phase, role='counterpart', platform_name=plat, verify=verify, static_only=static_only)
            advertised = list(cli['advertised_flags'])
            observed = []
            blocked = []
            qualified = False
            qualification = None
            if cli['found']:
                observed.append(f'cli:{cli["binary"]}={cli["version"] or "unknown"}')
            else:
                blocked.append(f'{cli["binary"]} not found on PATH')
            if provider == 'grok' and plat == 'android' and cli.get('elf_binary'):
                blocked.append('Android direct ELF grok binary is refused; guarded wrapper required')
            if not policy['supported']:
                blocked.append(policy['blocked_reason'])
            if provider == 'antigravity':
                if verify:
                    scope = 'review' if name == 'review-verify' else name
                    entry = agy_qual['verified'].get(scope)
                    if plat == 'android':
                        if entry and entry.get('qualified'):
                            qualified = True
                            qualification = entry['provenance']
                        else:
                            blocked.append((entry or {}).get('reason') or policy['blocked_reason'])
                else:
                    if agy_qual['read_only']:
                        qualified = True
                        qualification = agy_qual['read_only']
                    elif cli['found']:
                        observed.append('read-only-isolation-unverified')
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
        f'Python: {host["python"]["version"]} ({host["python"]["resolved"]})',
        f'Git: {host["git"]["version"] or "missing"}'
        + (' [Apple Git]' if host['git'].get('is_apple_git') else ''),
        f'UTF-8 locale ready: {host["locale"]["utf8_ready"]} '
        f'(fs={host["locale"]["filesystem_encoding"]}, pref={host["locale"]["preferred_encoding"]})',
        f'Process observation: {host["process_observation"]["available"]} ({host["process_observation"]["backend"]})',
        'CLIs:',
    ]
    for provider, cli in report['clis'].items():
        if cli['found']:
            flags = ', '.join(cli['advertised_flags']) or 'none probed'
            lines.append(f'  - {provider} ({cli["binary"]}): {cli["version"] or "unknown"} '
                         f'[advertised: {flags}]')
        else:
            lines.append(f'  - {provider} ({cli["binary"]}): missing')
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
    print(json.dumps(report, indent=2) if args.as_json else format_summary(report))
    return 0


if __name__ == '__main__':
    sys.exit(main())
