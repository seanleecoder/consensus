"""Common platform environment and minimal headless-Claude defaults for counterpart calls.

Tool access, settings discovery, session persistence and slash commands are caller
policy: consensus needs project settings, so it never passes --setting-sources user.
Antigravity and Codex may use base_env, never Claude's overlay implicitly.
"""
import os

ENV_ALLOWLIST = ('HOME', 'PATH', 'PREFIX', 'TMPDIR', 'LANG', 'USER', 'ANDROID_ROOT', 'ANDROID_DATA',
                 'LD_LIBRARY_PATH', 'SSL_CERT_FILE', 'SSL_CERT_DIR')
CLAUDE_FLAGS = ('--permission-mode', 'dontAsk', '--no-chrome')


def base_env(*passthrough, **extra):
    """The allowlist plus any passthrough keys that are set, then explicit extras."""
    return {**{key: os.environ[key] for key in (*ENV_ALLOWLIST, *passthrough) if key in os.environ}, **extra}


def claude_env(**extra):
    return base_env(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1', **extra)


def claude_settings(**extra):
    return {'disableAllHooks': True, 'autoMemoryEnabled': False, **extra}
