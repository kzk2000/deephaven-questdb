# Deephaven IDE publishing patch

This patch targets **web-client-ui v1.34.2**, commit
`a4f165ab5a7128f841aa56cc795289a1556992ca`, the UI bundled in our
`deephaven-qdb:43.1` image. It adds:

- A Publish button in the top-right toolbar when a dashboard tab is active.
- A modal containing the authenticated portal publishing page.
- Provenance recording after a successful **Run** of a saved Python notebook.
  Run Selected and console execution do not claim file provenance.

The full-run wrapper executes the original source with its notebook filename,
then records newly created/replaced public variables, source path, and SHA-256 in
`/data/storage/.portal-publish-runs.json`. Failed full runs invalidate earlier
associations for that source. This user-owned metadata is only a selection hint:
the portal verifies the saved-source hash and starts an isolated application-mode
preview before allowing publication.

The Dockerfile builds upstream source plus this patch. The portal serves the
compiled `/ide/` assets on personal workspace origins through a Traefik router
with SSO and the existing owner check. Deephaven RPC, JS API, plugin assets, and
published-app embeds still go to the engine. The service therefore does not need
to restart a personal workspace to update the toolbar. Reload the browser after
saving open notebooks to load a new IDE build.

The modal's portal document permits framing only by the signed-in user's own
workspace origin. Publishing is disabled when an administrator opens another
user's workspace. The backend uses its authenticated user rather than a username
supplied by the browser.

When upgrading Deephaven, inspect the bundled `ui-version`, rebase the patch on
that exact upstream tag, and repeat type checking plus live Run → Preview →
Publish validation. Do not silently apply this patch to a different UI version.

Upstream source: https://github.com/deephaven/web-client-ui/tree/v1.34.2

## Validation

Run portal tests with `python -m unittest discover -s docker/portal/test` and
frontend checks with `npm run build && npm test` in `docker/portal/frontend`.
The patched upstream workspace also passes `npm run types` after building its
necessary assets and packages.

For the opt-in live publishing test, install frontend dependencies, set
`PUBLISH_TEST_USER` and `PUBLISH_TEST_PASSWORD` to the local demo owner's login,
and run `node docker/portal/frontend/scripts/e2e-publish.mjs`. This opens the saved
`portal_publish_demo.py` through File Explorer, runs it, verifies automatic source
and app-name selection, previews the charts, and **publishes a new version** of
`synthetic-market-demo`. It expects the existing demo app and local tenants stack
at `dh.localhost:8000`. Screenshots go to `/tmp/ide-publish-*.png`.
