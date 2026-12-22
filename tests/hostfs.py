"""Host filesystem capabilities the offline tests depend on."""
import os

from consensus_core import platform_policy


def link_or_skip(test, *pairs):
    """Create real hard links. Skip only where Android forbids them; elsewhere a failure is a failure."""
    try:
        for source, target in pairs:
            os.link(source, target)
    except (AttributeError, PermissionError) as error:
        if not platform_policy.is_android():
            raise
        test.skipTest(f'Android refuses hard links to app data: {error}')
