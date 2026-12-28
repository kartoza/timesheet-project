"""Sentry setup, loaded before the Django settings.

Nothing is sent unless SENTRY_DSN is set. The app stores staff names, emails
and timesheet descriptions, so identities, request bodies, query strings, SQL
parameters and local variables are never collected.
"""
import logging
import os
import sys
from contextlib import nullcontext

import sentry_sdk
from sentry_sdk.crons import monitor
from sentry_sdk.integrations.logging import (
    LoggingIntegration,
    ignore_logger,
    ignore_logger_for_events,
)

PRODUCTION = 'production'

# These log ERPNext auth headers, timesheet payloads or raw ERPNext responses.
SENSITIVE_LOGGERS = (
    'timesheet.utils.erp',
    'timesheet.api_views.erpnext_oauth',
)


def get_environment():
    default = (
        PRODUCTION
        if os.getenv('DJANGO_SETTINGS_MODULE') == 'core.settings.prod'
        else 'development'
    )
    return os.getenv('SENTRY_ENVIRONMENT') or default


def get_traces_sample_rate():
    return 0.1 if get_environment() == PRODUCTION else 1.0


def init_sentry():
    dsn = os.getenv('SENTRY_DSN')
    if not dsn or sys.argv[1:2] == ['test']:
        return

    for name in SENSITIVE_LOGGERS:
        ignore_logger(name)  # Sentry Logs
        ignore_logger_for_events(name)  # Events and breadcrumbs

    # The release defaults to SENTRY_RELEASE, then the current git commit.
    sentry_sdk.init(
        dsn=dsn,
        environment=get_environment(),
        traces_sample_rate=get_traces_sample_rate(),
        data_collection={
            'user_info': False,
            'cookies': {'mode': 'off'},
            'http_headers': {
                'request': {
                    'mode': 'allowlist',
                    'terms': ['content-type', 'user-agent'],
                },
            },
            'http_bodies': [],
            'url_query_params': {'mode': 'off'},
            'database_query_data': False,
            'stack_frame_variables': False,
        },
        integrations=[
            LoggingIntegration(
                level=logging.WARNING,
                breadcrumb_level=logging.WARNING,
                event_level=logging.ERROR,
            ),
        ],
    )


def get_frontend_config():
    """Return the browser SDK options, or None when it is not configured."""
    dsn = os.getenv('SENTRY_FRONTEND_DSN')
    if not dsn:
        return None
    return {
        'dsn': dsn,
        'environment': get_environment(),
        'release': sentry_sdk.get_client().options.get('release'),
        'tracesSampleRate': get_traces_sample_rate(),
    }


def monitor_cron(slug, crontab, max_runtime):
    """Report a scheduled job to Sentry Crons, in production only."""
    if get_environment() != PRODUCTION:
        return nullcontext()
    return monitor(
        monitor_slug=slug,
        monitor_config={
            'schedule': {'type': 'crontab', 'value': crontab},
            'timezone': 'UTC',
            'checkin_margin': 10,
            'max_runtime': max_runtime,
        },
    )
