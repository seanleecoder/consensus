"""Phase-specific model views; full pinned artifacts remain the audit authority."""
from pathlib import Path
import json

from .errors import Failed


def candidate_index(registry):
    """Exclude storage bookkeeping; preserve every semantic/source/history field.

    Unknown fields force the complete entry, so a future format cannot silently
    lose a new limitation. History stays complete until a separately tested
    revision-relative projection exists.
    """
    # recurrence_of: only candidates inherited from older runs still have it.
    fields = ('id', 'origin', 'claim', 'path', 'line', 'excerpt', 'reason', 'evidence',
              'root_id', 'source_id', 'ref', 'url', 'orig_path', 'orig_line', 'orig_side',
              'orig_commit', 'location_status', 'previous', 'reopens', 'recurrence_of',
              'duplicate_of', 'closure', 'provider_keys', 'source_sha', 'path_raw')
    known = set(fields) | {'round'}
    return [{key: c[key] for key in fields if key in c} if set(c) <= known else dict(c)
            for c in registry]


def proposal_text(proposal):
    # Candidate claims already appear in the index. This is the complete current
    # proposal, including wording and reasons, without duplicating those claims.
    return json.dumps(proposal, ensure_ascii=False, separators=(',', ':'))


def execution_manifest(run, state, history):
    """A complete short index of history, which must come from capture.execution_history:
    that already checked each ledger's hashes, scope, session and sources against the pins."""
    root = Path(run).resolve()
    pins = {pin['turn']: pin for pin in state['executions']}
    rows = []
    for turn in history:
        ledger = Path('executions', f'{turn["turn"]:03}', 'commands.json')
        artifact = (root / ledger).resolve()
        recorded = Path(turn['artifact'])
        # Earlier binaries stored relative paths without the caller's cwd.
        # Their location cannot be reconstructed after chdir. The canonical
        # ledger above was already read and hash/identity-checked by capture;
        # use it without rewriting the pinned historical record.
        # An absolute path from a run moved to another parent still ends in
        # its generated run name, turn and ledger filename; content, session
        # and source pins were already validated by execution_history.
        if (recorded.is_absolute() and recorded.resolve() != artifact
                and recorded.parts[-4:] != (root.name, *ledger.parts)):
            raise Failed('execution manifest reference belongs to another run')
        pin = pins[turn['turn']]
        rows.append({'turn': turn['turn'], 'phase': turn['phase'], 'provider': turn['provider'],
                     'session': turn['session'], 'artifact': str(artifact), 'sha256': pin['sha'],
                     'raw_sha256': pin['raw_sha'], 'limitations': turn['limitations'],
                     'commands': [{'tool_id': c['id'], 'status': c['status'], 'exit_code': c['exit_code']}
                                  for c in turn['commands']]})
    return ('\nObserved counterpart command manifest (cumulative; source-bound, not proof of candidate truth). '
            'Read referenced full commands/output for relevance; history is reconstructible from these artifacts.'
            + (' No completed commands observed yet.\n' if not rows else '\n')
            + json.dumps(rows, separators=(',', ':')))
