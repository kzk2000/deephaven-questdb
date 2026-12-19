# Data Workspace preview

React + TypeScript frontend for the existing Python portal. The initial release
covers the overview and navigation at **`/preview/`**. The original `/` page and
existing Apps, Chat, Connections, and administration screens remain available.

The same bundle also renders the IDE's publishing dialog (`/publish`, `src/Publish.tsx`; see
`../ide-patch/README.md`); `main.tsx` picks the page by path.

## Build and run

Use Node 24 or newer and npm (CI builds with Node 24, the portal image with Node 26):

```sh
cd docker/portal/frontend
npm ci
npm run build
```

The Python portal serves `frontend/dist` behind its existing authentication.
The portal Dockerfile builds these assets in a Node stage and copies only the
compiled output into the Python runtime. No Node process is required in production.
Rebuild and recreate the portal service with `make tenants-up` (or the Compose files and
environment of your deployment).

For UI development, `npm run dev` serves `/preview/` and proxies `/api` to a local
Python portal on port 8080. For complete authentication and navigation behavior,
use the built assets through the portal's own origin. The Vite proxy is not an SSO
proxy and does not forward a trusted identity by itself.

## Agreed design

- Mixed research/developer and business audience; a balanced overview is the entry point.
- Data Workspace wordmark; restrained, muted enterprise styling.
- Desktop first; responsive tablet and phone layouts.
- Light by default, optional persistent dark theme.
- Simple operational status; technical administration stays in existing screens.
- Apps offer search, ownership filters, grid/list modes, favorites, and recents.
- Favorites and recents are scoped to the signed-in username in this browser's
  local storage. They do not sync across devices. Recents track app links opened
  from this preview, not activity elsewhere in the platform. Only apps returned by
  the current user's authorized API response appear, including in favorites.

The overview's workspace action opens the existing Deephaven workspace in a new
tab; it can explicitly start an absent/stopped workspace. Merely reading the
preview API does not start a personal workspace. Chat and Connections appear only
when enabled. Apps management and Administration link to existing portal screens.

This preview does not embed the workspace or the assistant and does not replace the chat / app management pages.

Deephaven Enterprise informed the distinction between published computation and
its views, and the app catalog's owner/status organization:

- https://deephaven.io/enterprise/docs/query-management/ui-queries/
- https://deephaven.io/enterprise/docs/interfaces/web/dashboards/

Independent saved dashboard layouts, scheduling, replicas, and Enterprise PQ
execution semantics are not implemented by this preview.

## API and validation

`GET /api/preview/overview` returns the current user, workspace state, enabled
features, and permission-filtered app display metadata. It omits keys, notebook
source, exception details, and app viewer lists. It uses the same existing portal
identity and app permissions; no new authentication system is introduced.

`POST /api/preview/server/start` starts only the authenticated user's workspace.
It requires the `X-Qdb-Preview: 1` custom header to reject cross-origin forms.
The browser refreshes status every 15 seconds while visible, marks failures, and
disables workspace start when status is unavailable. Static preview assets also
pass through portal authentication; asset resolution is restricted to the build.

```sh
# From the repository root, after building the frontend:
python3 -m unittest discover -s docker/portal/test -p 'test_*.py'
# From this directory; CHROME_BIN overrides the installed Chrome path:
npm test
```

Browser tests use explicit response fixtures to cover interactions, loading
failures, user preference isolation, disabled services, themes, and responsive
layout. They do not replace live SSO/backend checks. Screenshots under
`test-results/` are fixtures for visual review, not claims of live app availability.
