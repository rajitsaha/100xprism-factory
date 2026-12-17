"""Vercel entrypoint for the prism-ledger portal (Vercel project root: prism-ledger/deploy/vercel).

Settings come from the project's environment variables; see docs/portal-deploy.md.
"""

from prism_ledger.portal.app import build

app = build()
