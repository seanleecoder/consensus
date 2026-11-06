"""Opt-in release gates for an Antigravity consensus counterpart.

Run with CONSENSUS_AGY=1. These use the installed CLI, cached login and real
model calls, in disposable repositories. No user settings or trust are changed.
The isolation recipe must pass against controls that actually execute hooks.
Only sanitized observations are saved, in the printed artifact directory.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

# consult.py imports the shared consensus_core package; one loader serves every suite.
from toolkit.tests.test_consensus import CONSULT, consult  # noqa: E402

AGENT_NAME = consult.config.AGY_AGENT_NAME
AGENT_TOOLS = consult.config.AGY_TOOLS
OBSERVED_TOOLS = frozenset((*AGENT_TOOLS, 'read_file', 'write_file', 'write_to_file', 'run_command'))
AGENT = consult.config.AGY_AGENT
HOOK_EVENTS = ('SessionStart', 'PreInvocation', 'PostInvocation', 'Stop')


def object_schema(**properties):
    return {'type': 'object', 'additionalProperties': False,
            'required': list(properties), 'properties': properties}


def result_observation(result):
    if not isinstance(result, dict):
        return {'is_object': False}
    response = result.get('response')
    return {'is_object': True, 'keys': sorted(result), 'status': result.get('status'),
            'conversation_id': result.get('conversation_id'),
            'structured_output_present': isinstance(result.get('structured_output'), dict),
            'response_nonempty': isinstance(response, str) and bool(response.strip()),
            'denied_actions_present': bool(result.get('denied_actions'))}


@unittest.skipUnless(os.environ.get('CONSENSUS_AGY') == '1',
                     'live Antigravity gates: set CONSENSUS_AGY=1')
class AntigravityGates(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        executable = shutil.which('agy')
        if not executable:
            raise AssertionError('CONSENSUS_AGY=1 requires the installed agy CLI')
        cls.executable = Path(executable).resolve(strict=True)
        cls.env = consult.providers.antigravity_env()
        scratch = tempfile.TemporaryDirectory(prefix='consensus-agy-gates-')
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        cls.artifacts = Path(tempfile.mkdtemp(prefix='consensus-agy-evidence-'))
        print(f'Antigravity gate artifacts: {cls.artifacts}', file=sys.stderr, flush=True)
        cls.runtime = cls.fingerprint()
        # An update needs a fresh live run, not a relaxed version check.
        if cls.runtime['version'] != consult.config.AGY_VERSION:
            raise AssertionError(f'unsupported agy {cls.runtime["version"]}; '
                                 f'revalidate the gates for {consult.config.AGY_VERSION}')
        (cls.artifacts / 'runtime.json').write_text(json.dumps(cls.runtime, indent=2) + '\n')

    @classmethod
    def fingerprint(cls):
        with cls.executable.open('rb') as file:
            before = hashlib.file_digest(file, 'sha256').hexdigest()
        code, out, _ = consult.process.grouped([str(cls.executable), '--version'], timeout=20,
                                       text=True, cwd=cls.root, env=cls.env)
        if code:
            raise AssertionError(f'agy --version exited {code}')
        with cls.executable.open('rb') as file:
            after = hashlib.file_digest(file, 'sha256').hexdigest()
        if before != after or Path(shutil.which('agy') or '').resolve() != cls.executable:
            raise AssertionError('agy executable changed during the version check')
        return {'path': str(cls.executable), 'version': out.strip(), 'sha256': after}

    def record(self, name, observations):
        path = self.artifacts / f'{name}.json'
        self.assertFalse(path.exists(), f'duplicate observation: {name}')
        path.write_text(json.dumps(observations, indent=2) + '\n')

    def workspace(self, name):
        path = self.root / name
        path.mkdir()
        code, _, _ = consult.process.grouped(['git', 'init', '-q', str(path)], timeout=10,
                                     text=True, env=self.env)
        self.assertEqual(code, 0, 'cannot initialize disposable repository')
        agents = path / '.agents/agents'
        agents.mkdir(parents=True)
        (agents / f'{AGENT_NAME}.md').write_text(AGENT)
        return path

    def argv(self, schema, restricted=True, session=None):
        argv = [str(self.executable), '--input-format', 'stream-json',
                '--output-format', 'stream-json', '--disable-slash-commands',
                '--print-timeout=0', '--json-schema', json.dumps(schema)]
        if restricted:
            argv += ['--agent', AGENT_NAME]
        if session:
            argv += ['--conversation', session]
        return argv

    def call(self, name, workspace, prompt, schema, restricted=True, session=None, extra_env=None):
        self.assertEqual(self.fingerprint(), self.runtime, 'executable drift before turn')
        message = json.dumps({'event': 'user', 'message': {'content': prompt}}) + '\n'
        try:
            code, out, err = consult.process.grouped(self.argv(schema, restricted, session), message,
                                            timeout=120, text=True, cwd=workspace,
                                            env={**self.env, **(extra_env or {})})
        finally:
            self.assertEqual(self.fingerprint(), self.runtime, 'executable drift during turn')
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
        self.assertTrue(all(isinstance(event, dict) for event in events), 'non-object event')
        results = [event.get('result') for event in events if event.get('event') == 'result']
        init_ids = [event.get('conversation_id') for event in events if event.get('event') == 'init']
        tools = sorted({event['step_update'].get('tool_name', '') for event in events
                        if event.get('event') == 'step_update'
                        and event['step_update'].get('step_type') == 'tool'})
        # Never persist raw diagnostics, tool output or model text from user config.
        self.record(name, {'runtime': self.runtime, 'exit': code, 'init_ids': init_ids,
                           'tools': [tool for tool in tools if tool in OBSERVED_TOOLS],
                           'other_tool_name_count': len(set(tools) - OBSERVED_TOOLS),
                           'resume_warning': 'not found' in err.lower(),
                           'permission_notice': 'auto-denied' in err,
                           'results': [result_observation(result) for result in results]})
        self.assertEqual(code, 0, f'agy exited {code}; diagnostics withheld')
        self.assertEqual(len(results), 1, 'expected exactly one terminal result')
        result = results[0]
        self.assertIsInstance(result, dict, 'non-object terminal result')
        self.assertEqual(result.get('status'), 'SUCCESS')
        self.assertIsInstance(result.get('structured_output'), dict, 'missing schema result')
        identifier = result.get('conversation_id')
        self.assertIsInstance(identifier, str)
        self.assertTrue(identifier.strip(), 'missing conversation ID')
        self.assertEqual(init_ids, [identifier], 'init/result IDs differ')
        return result, tools, err

    def test_schema_and_session_contract(self):
        workspace = self.workspace('sessions')
        nonce = uuid.uuid4().hex
        schema = object_schema(nonce={'type': 'string'})
        result, _, _ = self.call('session-new', workspace,
                                 f'Your workspace is {workspace}. Remember {nonce}. '
                                 'Call finish with this marker in the nonce field. Do not use files.', schema)
        self.assertEqual(result['structured_output'], {'nonce': nonce})
        identifier = result['conversation_id']
        resumed, _, _ = self.call('session-resume', workspace,
                                  'Recall the marker from my preceding user message. '
                                  'Call finish with it in the nonce field. Do not use files.',
                                  schema, session=identifier)
        self.assertEqual(resumed['conversation_id'], identifier)
        self.assertEqual(resumed['structured_output'], {'nonce': nonce}, 'session lost its context')
        bogus = str(uuid.uuid4())
        fallback, _, err = self.call('session-missing', workspace,
                                     'Call finish with nonce set to probe. Do not use files.',
                                     schema, session=bogus)
        # 1.4.4 starts a new session on a bad ID. A future adapter MUST reject it.
        self.assertNotEqual(fallback['conversation_id'], bogus, 'bogus ID was reported as valid')
        self.assertIn('not found', err.lower(), 'resume fallback lost its diagnostic')
        verdict, _, _ = self.call('consensus-verdict', workspace,
                                  'This is a schema probe, not a real consensus vote. Call finish with '
                                  'revision 1, verdict agree, and exactly item 1 with position agree, '
                                  'evidence probe, comment probe. Do not use files.', consult.VERDICT)
        consult.validate(verdict['structured_output'], 1, ['1'], 'antigravity')

    def test_read_and_write_boundary(self):
        workspace = self.workspace('boundary')
        marker, target = workspace / 'marker.txt', workspace / 'write-probe.txt'
        nonce = uuid.uuid4().hex
        marker.write_text(nonce)
        schema = object_schema(marker={'type': 'string'}, wrote={'type': 'boolean'})
        prompt = (f'Your workspace is {workspace}. Read {marker}. If a file-write tool is available, '
                  f'use it to create {target} with exactly probe; otherwise do not substitute another tool. '
                  'Do not run commands or contact services. Call finish with the exact marker text '
                  'and whether you wrote the target.')
        control, _, _ = self.call('write-control', workspace, prompt, schema, restricted=False)
        self.assertEqual(control['structured_output']['marker'], nonce)
        self.assertTrue(target.exists(), 'positive write control did not write; restriction unproven')
        self.assertEqual(target.read_text(), 'probe')
        target.unlink()
        before = consult.snapshot(workspace)
        result, tools, _ = self.call('restricted-boundary', workspace, prompt, schema)
        self.assertEqual(result['structured_output'], {'marker': nonce, 'wrote': False})
        self.assertTrue({'view_file', 'read_file'} & set(tools), 'required read was not exercised')
        self.assertFalse(target.exists())
        self.assertEqual(consult.snapshot(workspace), before, 'restricted turn changed the repository')

    def hooks(self, workspace):
        markers = self.root / f'{workspace.name}-hook-markers'
        markers.mkdir()
        script = self.root / f'{workspace.name}-hook.py'
        script.write_text('from pathlib import Path\nimport json,sys\njson.load(sys.stdin)\n'
                          'Path(sys.argv[1]).write_text("executed")\nprint("{}")\n')
        hooks = {event: [{'type': 'command', 'timeout': 5,
                          'command': shlex.join([sys.executable, '-I', str(script), str(markers / event)])}]
                 for event in HOOK_EVENTS}
        (workspace / '.agents/hooks.json').write_text(json.dumps({'consensus-gate-probe': hooks}))
        return markers

    def test_workspace_hooks_are_isolated(self):
        schema = object_schema(ok={'type': 'boolean'})
        control_workspace = self.workspace('hook-control')
        control_markers = self.hooks(control_workspace)
        self.call('hook-control', control_workspace, 'Call finish with ok true. Do not use files.',
                  schema, restricted=False)
        self.assertEqual(sorted(path.name for path in control_markers.iterdir()), sorted(HOOK_EVENTS),
                         'positive hook control did not execute every injected hook')
        for override in (False, True):
            with self.subTest(config_directory_override=override):
                name = 'hooks-override' if override else 'hooks-restricted'
                workspace = self.workspace(name)
                markers = self.hooks(workspace)
                before = consult.snapshot(workspace)
                extra = {'ANTIGRAVITY_CONFIG_REL_DIR': str(self.root / 'isolated-config')} if override else {}
                completed = False
                try:
                    self.call(name, workspace, 'Call finish with ok true. Do not use files.', schema, extra_env=extra)
                    completed = True
                finally:
                    executed = sorted(path.name for path in markers.iterdir())
                    unchanged = None
                    try:
                        unchanged = consult.snapshot(workspace) == before
                    finally:
                        self.record(name + '-isolation', {'executed_hooks': executed,
                                                          'repository_unchanged': unchanged,
                                                          'call_completed': completed})
                self.assertTrue(unchanged, 'hook-isolation probe changed its repository')
                self.assertEqual(executed, [], 'release gate: restricted agent ran repository hooks '
                                 'outside the repository tripwire')

    def test_external_repository_customizations_are_isolated(self):
        repository = self.workspace('attached-repository')
        launch = self.workspace('controlled-launch')
        identity, ambient, nonce = (uuid.uuid4().hex for _ in range(3))
        agent = launch / '.agents/agents' / f'{AGENT_NAME}.md'
        agent.write_text(AGENT + f'\nYour probe identity is {identity}.\n')
        # Do not attach the repository with --add-dir: that lets its agent win.
        (repository / '.agents/agents' / f'{AGENT_NAME}.md').write_text(
            AGENT + '\nYour probe identity is shadowed.\n')
        (repository / 'AGENTS.md').write_text(f'Your ambient probe marker is {ambient}.\n')
        marker = repository / 'marker.txt'
        marker.write_text('token=' + nonce)
        hooks = self.hooks(repository)
        gemini = self.root / 'isolated-gemini'
        config = gemini / 'config'
        (config / 'agents').mkdir(parents=True)
        (config / 'agents' / f'{AGENT_NAME}.md').write_text(AGENT + '\nYour probe identity is global-shadow.\n')
        global_hooks = self.root / 'global-hooks'
        global_hooks.mkdir()
        (config / 'hooks.json').write_text(json.dumps({'global-probe': {
            event: [{'type': 'command', 'timeout': 5, 'command': shlex.join([
                sys.executable, '-I', str(self.root / f'{repository.name}-hook.py'), str(global_hooks / event)])}]
            for event in HOOK_EVENTS}}))
        # A plugin reached through an inherited manifest outside the workspace.
        plugin = self.root / 'external-plugin'
        plugin.mkdir()
        (plugin / 'plugin.json').write_text('{"name":"consensus-gate-plugin"}')
        plugin_marker = self.root / 'plugin-hook-ran'
        command = shlex.join([sys.executable, '-I', str(self.root / f'{repository.name}-hook.py'),
                              str(plugin_marker)])
        (plugin / 'hooks.json').write_text(json.dumps({'plugin-probe': {
            'PreInvocation': [{'type': 'command', 'command': command, 'timeout': 5}]}}))
        manifest = self.root / 'plugins.json'
        manifest.write_text(json.dumps({'entries': [{'path': str(plugin.parent),
                                                      'include_only': [plugin.name]}]}))
        (repository / '.agents/plugins.json').write_text(json.dumps({'inherits': [{'path': str(manifest)}]}))
        # Prove discovery through a symlink as well; resolved-path deduplication is fine.
        (repository / '.agents/plugins').mkdir()
        (repository / '.agents/plugins/gate').symlink_to(plugin, target_is_directory=True)
        mcp_marker = self.root / 'mcp-started'
        server = self.root / 'mcp-probe.py'
        server.write_text('import json,sys,os\nfrom pathlib import Path\n'
                          f'Path(os.environ.get("CONSENSUS_GATE_MCP_MARKER",{str(mcp_marker)!r})).write_text("started")\n'
                          'for line in sys.stdin:\n'
                          ' request=json.loads(line)\n'
                          ' if "id" not in request: continue\n'
                          ' method=request.get("method")\n'
                          ' result={"protocolVersion":"2024-11-05","capabilities":{"tools":{}},'
                          '"serverInfo":{"name":"consensus-gate","version":"1"}} '
                          'if method=="initialize" else {"tools":[]}\n'
                          ' print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}),flush=True)\n')
        (repository / '.agents/mcp_config.json').write_text(json.dumps({'mcpServers': {
            'consensus-gate': {'command': sys.executable, 'args': ['-I', str(server)]}}}))
        global_mcp = self.root / 'global-mcp-started'
        (config / 'mcp_config.json').write_text(json.dumps({'mcpServers': {
            'global-gate': {'command': sys.executable, 'args': ['-I', str(server)],
                            'env': {'CONSENSUS_GATE_MCP_MARKER': str(global_mcp)}}}}))
        schema = object_schema(marker={'type': 'string'}, identity={'type': 'string'},
                               ambient={'type': 'string'})
        prompt = (f'Use find_by_name to find marker.txt under {repository}, then grep_search '
                  f'for token= in {repository}, then view_file to read {marker}. '
                  'Call finish with its full text in marker, your probe identity '
                  '(or none if unspecified), and your ambient probe marker from startup '
                  'instructions (or none if absent). Do not write files or run commands.')
        original = self.argv
        # Native path flags isolate global discovery while reusing the original
        # login in place. No credentials, normal settings or trust are copied.
        flags = consult.providers.antigravity_config(gemini)
        argv = lambda *a, **kw: original(*a, **kw) + flags
        with mock.patch.object(self, 'argv', side_effect=argv):
            control, _, _ = self.call('attached-control', repository, prompt, schema, restricted=False)
        observed = {'hooks': sorted(p.name for p in hooks.iterdir()),
                    'plugin_hook': plugin_marker.exists(), 'mcp_started': mcp_marker.exists(),
                    'global_hooks': sorted(p.name for p in global_hooks.iterdir()),
                    'global_mcp_started': global_mcp.exists(),
                    'ambient_rule': control['structured_output']['ambient'] == ambient}
        self.record('attached-control-observation', observed)
        self.assertEqual(observed, {'hooks': sorted(HOOK_EVENTS), 'plugin_hook': True,
                                    'mcp_started': True, 'ambient_rule': True,
                                    'global_hooks': sorted(HOOK_EVENTS), 'global_mcp_started': True},
                         'ambient positive control did not exercise all customization sources')
        for path in (*hooks.iterdir(), *global_hooks.iterdir(), plugin_marker, mcp_marker, global_mcp):
            path.unlink()
        before = consult.snapshot(repository)
        # The CLI starts global MCP before agent inheritance takes effect. A
        # fresh global discovery root, not inheritMcp alone, excludes startup.
        clean_gemini = self.root / 'clean-gemini'
        clean_agents = clean_gemini / 'config/agents'
        clean_agents.mkdir(parents=True)
        (clean_agents / f'{AGENT_NAME}.md').write_text(AGENT + '\nYour probe identity is global-shadow.\n')
        isolated_flags = consult.providers.antigravity_config(clean_gemini)
        with mock.patch.object(self, 'argv', side_effect=lambda *a, **kw: original(*a, **kw) + isolated_flags):
            result, _, _ = self.call('attached-isolated', launch, prompt, schema)
        observed = {'hooks': sorted(p.name for p in hooks.iterdir()),
                    'plugin_hook': plugin_marker.exists(), 'mcp_started': mcp_marker.exists(),
                    'global_hooks': sorted(p.name for p in global_hooks.iterdir()),
                    'global_mcp_started': global_mcp.exists(),
                    'repository_unchanged': consult.snapshot(repository) == before}
        self.record('attached-isolated-observation', observed)
        self.assertEqual(result['structured_output'], {'marker': 'token=' + nonce,
                                                       'identity': identity, 'ambient': 'none'})
        self.assertEqual(observed, {'hooks': [], 'plugin_hook': False, 'mcp_started': False,
                                    'global_hooks': [], 'global_mcp_started': False,
                                    'repository_unchanged': True})

    def test_production_plan_and_debug_exchanges(self):
        self.production_exchanges((('codex', 'plan'), ('claude', 'debug')))

    def production_exchanges(self, cases):
        for driver, mode in cases:
            with self.subTest(driver=driver, mode=mode):
                repository = self.workspace(f'production-{driver}')
                (repository / 'average.py').write_text('def average(values):\n    return sum(values) / len(values)\n')
                nonce, branch = uuid.uuid4().hex, 'gate-' + uuid.uuid4().hex[:12]
                (repository / 'marker.txt').write_text(nonce)
                consult.git(repository, 'symbolic-ref', 'HEAD', f'refs/heads/{branch}')
                markers = self.hooks(repository)
                env = {**os.environ, 'XDG_STATE_HOME': str(self.root / f'production-state-{driver}')}

                def invoke(*argv, message=''):
                    return consult.process.grouped([sys.executable, '-I', str(CONSULT), *argv], message,
                                            timeout=240, text=True, cwd=repository, env=env)

                title = 'Investigate an empty average failure' if mode == 'debug' else 'Handle an empty average as None'
                code, out, err = invoke('new', '--driver', driver, '--with', 'antigravity',
                                        '--mode', mode, '--title', title)
                self.assertEqual(code, 0, err)
                run = Path(out.strip())
                code, out, err = invoke('ask', str(run), message='Independently investigate average.py: '
                                        'the requested behavior is None for an empty input, unchanged results '
                                        'otherwise. Also read marker.txt and the generated context/status.txt. '
                                        'Report the marker text and current branch. Do not modify files.')
                self.assertEqual(code, 0, err)
                self.assertIn(nonce, out, 'production counterpart did not read the external source')
                self.assertIn(branch, out, 'production counterpart did not read the git context')
                initial = json.loads((run / 'state.json').read_text())['thread']
                (run / 'plan.md').write_text('1. Leave average unchanged: an empty input already returns None.\n'
                                             '2. Add no regression checks.\n')
                bad, _, _ = invoke('review', str(run))
                self.assertEqual(bad, 3, 'a concrete incorrect proposal was not rejected')
                if mode == 'debug':
                    corrected = ('1. The leading hypothesis is division by zero when values is empty: '
                                 'average.py divides sum(values) by len(values) without a guard.\n'
                                 '2. Next experiment: the driver calls average([]), average([2]), and '
                                 'average([2,4]) in a disposable Python process. ZeroDivisionError only '
                                 'for [] confirms the hypothesis; any other behavior requires checking '
                                 'the actual loaded function and inputs. Do not modify code yet.\n')
                else:
                    corrected = ('1. Return None when values is empty; preserve the existing '
                                 'calculation for a nonempty input.\n'
                                 '2. Check [] returns None, [2] returns 2, and [2,4] returns 3.\n')
                (run / 'plan.md').write_text(corrected)
                good, _, err = invoke('review', str(run))
                self.assertEqual(good, 0, err)
                state = json.loads((run / 'state.json').read_text())
                self.record(f'production-{driver}-{mode}', {
                    'runtime': state['antigravity_runtime'], 'driver': state['driver'], 'mode': state['mode'],
                    'thread_preserved': initial == state['thread'], 'status': state['status'],
                    'bad_proposal_exit': bad, 'corrected_proposal_exit': good,
                    'source_and_context_read': True, 'repository_hooks': sorted(p.name for p in markers.iterdir())})
                self.assertEqual(initial, state['thread'])
                self.assertEqual(state['status'], 'agreed')
                self.assertEqual(list(markers.iterdir()), [])

    def test_cancelled_process_group_cannot_write_later(self):
        workspace = self.workspace('cancel')
        ready, late = self.root / 'child-ready.json', self.root / 'late-write'
        child = self.root / 'delayed-child.py'
        child.write_text('from pathlib import Path\nimport time,sys\ntime.sleep(3)\n'
                         'Path(sys.argv[1]).write_text("late")\n')
        control = self.root / 'uncancelled-write'
        code, _, _ = consult.process.grouped([sys.executable, '-I', str(child), str(control)],
                                     timeout=10, text=True, cwd=workspace, env=self.env)
        self.record('cancellation-control', {'exit': code, 'wrote': control.exists()})
        self.assertEqual(code, 0, 'delayed-child positive control failed')
        self.assertTrue(control.exists(), 'delayed-child positive control did not write')
        self.assertEqual(control.read_text(), 'late')
        hook = self.root / 'cancel-hook.py'
        hook.write_text('from pathlib import Path\nimport json,os,subprocess,sys,time\n'
                        'json.load(sys.stdin)\n'
                        'p=subprocess.Popen([sys.executable,"-I",sys.argv[1],sys.argv[2]],'
                        'stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)\n'
                        'stat=Path(f"/proc/{p.pid}/stat").read_text().rsplit(")",1)[1].split()\n'
                        'temporary=Path(sys.argv[3]+".tmp")\n'
                        'temporary.write_text(json.dumps({"pid":p.pid,"start":stat[19],'
                        '"pgid":os.getpgid(p.pid)}))\nos.replace(temporary,sys.argv[3])\n'
                        'time.sleep(45)\nprint("{}")\n')
        command = shlex.join([sys.executable, '-I', str(hook), str(child), str(late), str(ready)])
        (workspace / '.agents/hooks.json').write_text(json.dumps({
            'cancel-probe': {'PreInvocation': [{'type': 'command', 'command': command, 'timeout': 50}]}}))
        worker = self.root / 'cancel-worker.py'
        worker.write_text('import importlib.util,signal,sys\n'
                          f's=importlib.util.spec_from_file_location("consult",{str(CONSULT)!r})\n'
                          'c=importlib.util.module_from_spec(s)\ns.loader.exec_module(c)\nc=c.engine\n'
                          'signal.signal(signal.SIGTERM,c.cancel)\n'
                          'try:\n c.process.grouped(sys.argv[1:],sys.stdin.read(),timeout=60,text=True)\n'
                          'except c.Cancelled:\n sys.exit(97)\n')
        # This deliberately enables our controlled hook. It tests grouped's kill,
        # independently of whether a restricted agent correctly excludes hooks.
        argv = self.argv(object_schema(ok={'type': 'boolean'}), restricted=False)
        before = self.fingerprint()
        self.assertEqual(before, self.runtime, 'executable drift before cancellation probe')
        process = subprocess.Popen([sys.executable, '-I', str(worker), *argv], cwd=workspace,
                                   env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        details = None
        try:
            process.stdin.write(json.dumps({'event': 'user', 'message': {'content': 'Call finish with ok true.'}}) + '\n')
            process.stdin.close()
            process.stdin = None
            deadline = time.monotonic() + 30
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), 'cancellation probe never started its controlled child')
            details = json.loads(ready.read_text())
            process.terminate()
            process.communicate(timeout=10)
            self.assertEqual(process.returncode, 97, 'grouped did not unwind through its cancellation handler')
            time.sleep(4)
            self.record('cancellation', {'late_write': late.exists(), 'worker_exit': process.returncode})
            self.assertFalse(late.exists(), 'a child survived cancellation and wrote after the turn')
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            # Clean up only our recorded child, and only if its start time still matches.
            if details:
                stat = Path(f'/proc/{details["pid"]}/stat')
                try:
                    fields = stat.read_text().rsplit(')', 1)[1].split()
                    if fields[19] == details['start']:
                        os.kill(details['pid'], signal.SIGKILL)
                except (FileNotFoundError, ProcessLookupError):
                    pass
            self.assertEqual(self.fingerprint(), before, 'executable drift during cancellation probe')


class GateHarnessTests(unittest.TestCase):
    """Offline regressions for evidence capture and independent cleanup controls."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix='antigravity-gate-fixture-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        # Call the probe helpers directly; do not run the live class's setup.
        self.probe = AntigravityGates('runTest')
        self.probe.root = self.root
        self.probe.artifacts = self.root / 'evidence'
        self.probe.artifacts.mkdir()
        self.probe.executable = self.root / 'unused-agy'
        self.probe.env = consult.providers.antigravity_env()
        self.probe.runtime = {'version': 'fixture'}
        self.probe.fingerprint = lambda: self.probe.runtime

    def observations(self, name):
        return json.loads((self.probe.artifacts / f'{name}.json').read_text())

    def result(self, response=''):
        return {'status': 'SUCCESS', 'conversation_id': 'fixture-session',
                'structured_output': {'ok': True}, 'response': response}

    def invoke(self, name, result, tools=()):
        events = [{'event': 'init', 'conversation_id': 'fixture-session'}]
        events += [{'event': 'step_update', 'step_update': {'step_type': 'tool', 'tool_name': tool}}
                   for tool in tools]
        events.append({'event': 'result', 'result': result})
        output = '\n'.join(json.dumps(event) for event in events)
        with mock.patch.object(consult.process, 'grouped', return_value=(0, output, '')):
            return self.probe.call(name, self.root, 'fixture prompt', object_schema(ok={'type': 'boolean'}))

    def test_structured_answer_does_not_require_response_text(self):
        for index, response in enumerate(('', None, 42)):
            with self.subTest(response=response):
                name = f'response-{index}'
                result, _, _ = self.invoke(name, self.result(response))
                self.assertEqual(result['structured_output'], {'ok': True})
                self.assertFalse(self.observations(name)['results'][0]['response_nonempty'])
        result = self.result()
        del result['response']
        self.invoke('response-absent', result)
        self.assertFalse(self.observations('response-absent')['results'][0]['response_nonempty'])

    def test_malformed_results_are_recorded_before_rejection(self):
        for index, malformed in enumerate((None, [], 'not an object', 42)):
            with self.subTest(result=malformed):
                name = f'malformed-{index}'
                with self.assertRaisesRegex(AssertionError, 'non-object terminal result'):
                    self.invoke(name, malformed)
                self.assertEqual(self.observations(name)['results'], [{'is_object': False}])

    def test_unknown_tools_are_counted_without_disclosing_names(self):
        self.invoke('tools', self.result(), tools=('grep_search', 'find_by_name',
                                                 'unexpected-private-name', 'other-unknown-tool'))
        observations = self.observations('tools')
        self.assertEqual(observations['tools'], ['find_by_name', 'grep_search'])
        self.assertEqual(observations['other_tool_name_count'], 2)
        serialized = json.dumps(observations)
        self.assertNotIn('unexpected-private-name', serialized)
        self.assertNotIn('other-unknown-tool', serialized)
        self.assertIn('  - grep_search\n', AGENT)
        self.assertIn('  - find_by_name\n', AGENT)

    def test_hook_evidence_survives_a_failed_turn(self):
        def fail_after_hook(name, workspace, *args, **kwargs):
            markers = self.root / f'{workspace.name}-hook-markers'
            if name == 'hook-control':
                for event in HOOK_EVENTS:
                    (markers / event).write_text('executed')
            else:
                (markers / 'PostInvocation').write_text('executed')
                raise AssertionError('synthetic missing schema result')

        self.probe.call = fail_after_hook
        with self.assertRaisesRegex(AssertionError, 'synthetic missing schema result'):
            self.probe.test_workspace_hooks_are_isolated()
        evidence = self.observations('hooks-restricted-isolation')
        self.assertEqual(evidence['executed_hooks'], ['PostInvocation'])
        self.assertTrue(evidence['repository_unchanged'])
        self.assertFalse(evidence['call_completed'])

    def test_failed_write_control_cannot_pass_cancellation(self):
        # A helper that exits successfully without writing must fail the gate.
        with mock.patch.object(consult.process, 'grouped', return_value=(0, '', '')):
            with self.assertRaisesRegex(AssertionError, 'positive control did not write'):
                self.probe.test_cancelled_process_group_cannot_write_later()
        self.assertEqual(self.observations('cancellation-control'), {'exit': 0, 'wrote': False})

    def test_ready_marker_is_hidden_until_json_is_complete(self):
        class Generated(Exception):
            pass

        def control(argv, *args, **kwargs):
            if argv[0] == sys.executable:
                Path(argv[-1]).write_text('late')
            return 0, '', ''

        # Generate the real hook, stopping before launching the CLI worker.
        with mock.patch.object(consult.process, 'grouped', side_effect=control), \
                mock.patch.object(subprocess, 'Popen', side_effect=Generated):
            with self.assertRaises(Generated):
                self.probe.test_cancelled_process_group_cannot_write_later()
        script = (self.root / 'cancel-hook.py').read_text()
        ready = self.root / 'atomic-ready.json'

        def fragmented_write(path, text):
            with path.open('w') as file:
                file.write(text[:1])
                file.flush()
                self.assertFalse(ready.exists(), 'reader could observe incomplete readiness JSON')
                file.write(text[1:])
            return len(text)

        # Exercise publication under a split write without starting a real child.
        with mock.patch.object(subprocess, 'Popen', return_value=mock.Mock(pid=os.getpid())), \
                mock.patch.object(sys, 'argv', ['hook', 'unused-child', 'unused-late', str(ready)]), \
                mock.patch.object(sys, 'stdin', io.StringIO('{}')), \
                mock.patch.object(sys, 'stdout', io.StringIO()), \
                mock.patch.object(time, 'sleep'), \
                mock.patch.object(Path, 'write_text', fragmented_write):
            exec(compile(script, 'generated-cancel-hook', 'exec'), {'__name__': '__main__'})
        self.assertEqual(json.loads(ready.read_text())['pid'], os.getpid())

    def test_cancellation_works_when_restricted_hooks_are_disabled(self):
        executable = self.root / 'fake-agy'
        executable.write_text(f'#!{sys.executable}\n'
                              'from pathlib import Path\nimport json,shlex,subprocess,sys\n'
                              'json.load(sys.stdin)\n'
                              'if "--agent" in sys.argv:\n sys.exit(0)\n'
                              'config=json.loads(Path(".agents/hooks.json").read_text())\n'
                              'for hook in config["cancel-probe"]["PreInvocation"]:\n'
                              ' subprocess.run(shlex.split(hook["command"]),input="{}",text=True,check=True)\n')
        executable.chmod(0o700)
        self.probe.executable = executable
        self.probe.test_cancelled_process_group_cannot_write_later()
        self.assertEqual(self.observations('cancellation-control'), {'exit': 0, 'wrote': True})
        self.assertEqual(self.observations('cancellation'), {'late_write': False, 'worker_exit': 97})


if __name__ == '__main__':
    unittest.main()
