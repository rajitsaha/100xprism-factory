"""Vercel entrypoint for the prism-ledger portal (Vercel project root: prism-ledger/deploy/vercel).

Vercel runs Python functions from ``api/``; vercel.json rewrites every path here, so the app
sees the original URL. A root ``app.py`` is only auto-detected for frameworks such as FastAPI,
not this Starlette app: it deployed as an empty static site.

Settings come from the project's environment variables; see docs/portal-deploy.md.
"""

from prism_ledger.portal.app import build

app = build()
