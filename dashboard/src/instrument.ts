import * as Sentry from '@sentry/react';

// Rendered by the `sentry_config` template tag. Absent when Sentry is off.
const element = document.getElementById('sentry-config');

if (element?.textContent) {
  Sentry.init({
    ...JSON.parse(element.textContent),
    integrations: (defaults) => [
      // Console messages can contain timesheet data.
      ...defaults.filter(({ name }) => !['Console', 'Breadcrumbs'].includes(name)),
      Sentry.breadcrumbsIntegration({
        dom: {
          // Labels and titles can contain staff names or descriptions.
          maskAttribute: (key, value) =>
            ['aria-label', 'title', 'alt'].includes(key) ? '***' : value,
        },
      }),
      Sentry.browserTracingIntegration(),
      Sentry.replayIntegration({
        maskAllText: true,
        maskAllInputs: true,
        blockAllMedia: true,
      }),
    ],
    dataCollection: {
      userInfo: false,
      cookies: false,
      httpHeaders: false,
      httpBodies: [],
      urlQueryParams: false,
      stackFrameVariables: false,
    },
    // Only same-origin requests get trace headers.
    tracePropagationTargets: [/^\/(?!\/)/],
    // Record only sessions in which an error happens.
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: 1.0,
  });
}
