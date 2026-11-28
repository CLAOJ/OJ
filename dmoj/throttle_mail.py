import copy
import hashlib
import time
import traceback

from django.conf import settings
from django.core.cache import caches
from django.utils.log import AdminEmailHandler

DEFAULT_THROTTLE = (10, 60)

# Per-error exponential backoff: the first occurrence mails at once, repeats of
# the same error wait 1m, 2m, 4m ... up to 6h between mails. The next mail says
# how many were suppressed. An error quiet for its delay + 6h starts over.
BACKOFF_BASE = 60
BACKOFF_MAX = 6 * 3600


def _cache():
    # Shared across gunicorn workers and celery; LocMem would be per process.
    return caches['mail_throttle' if 'mail_throttle' in settings.CACHES else 'default']


def new_email():
    cache = _cache()
    cache.add('error_email_throttle', 0, settings.DMOJ_EMAIL_THROTTLING[1])
    return cache.incr('error_email_throttle')


def signature(record):
    """Same logger + exception type + raising line = same error."""
    exc_type, _, tb = record.exc_info or (None, None, None)
    if tb is not None:
        frame = traceback.extract_tb(tb)[-1]
        where = '%s:%s' % (frame.filename, frame.lineno)
    else:
        where = record.getMessage()[:200]
    raw = '%s|%s|%s' % (record.name, exc_type.__name__ if exc_type else '', where)
    return 'error_email_backoff:' + hashlib.sha1(raw.encode('utf-8', 'replace')).hexdigest()


def backoff(key, now=None):
    """Return (send, suppressed_since_last_mail)."""
    # ponytail: get/set is not atomic, so a burst across workers can let a
    # duplicate through; the global window in new_email() still caps it.
    cache = _cache()
    now = time.time() if now is None else now
    state = cache.get(key)
    if state and now < state['until']:
        state['suppressed'] += 1
        cache.set(key, state, state['delay'] + BACKOFF_MAX)
        return False, 0
    delay = min(state['delay'] * 2, BACKOFF_MAX) if state else BACKOFF_BASE
    cache.set(key, {'until': now + delay, 'delay': delay, 'suppressed': 0}, delay + BACKOFF_MAX)
    return True, state['suppressed'] if state else 0


class ThrottledEmailHandler(AdminEmailHandler):
    def __init__(self, *args, **kwargs):
        super(ThrottledEmailHandler, self).__init__(*args, **kwargs)

        self.throttle = settings.DMOJ_EMAIL_THROTTLING[0]

    def emit(self, record):
        try:
            send, suppressed = backoff(signature(record))
            if not send:
                return
            if new_email() >= self.throttle:
                return
        except Exception:
            # Cache down: keep mailing rather than lose errors silently.
            traceback.print_exc()
            suppressed = 0
        if suppressed:
            record = copy.copy(record)
            record.msg = '[%d similar suppressed] %s' % (suppressed, record.getMessage())
            record.args = ()
        AdminEmailHandler.emit(self, record)
