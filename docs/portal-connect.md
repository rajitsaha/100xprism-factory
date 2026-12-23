# Connect machines and people to the portal

Every machine that uses AI coding tools can send its usage to one hosted portal. A machine never holds a database password, only an upload-only token, and its data belongs to **whoever approves it**. Replace `https://<portal>` with your portal's address. To run your own portal, see [Deploying the portal](portal-deploy.md).

## Connect a machine

You need an approved portal account, Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install --upgrade prism-ledger
prism-ledger login --portal https://<portal>     # check the code, then approve in the browser
prism-ledger service install                     # scans every minute, uploads every 5 minutes
```

Run `login` first: `service install` turns on uploads every 5 minutes only on a connected machine. Run `prism-ledger push` to upload now.

### Or let the Factory installer do it

`100xprism-factory install` sets up 100xPrism, Factory and prism-ledger together, and asks where your usage history should live. This needs Factory 0.6.0 or later and [Factory's prerequisites](../README.md#prerequisites), including Docker.

1. **This machine only:** usage is collected and shown on the local dashboard. You can connect to a portal later.
2. **A central portal too:** usage is collected on this machine straight away. You then sign in to the portal, and everything collected so far is uploaded, then new usage every 5 minutes.

If you skip the sign-in or are still waiting for approval, usage keeps collecting on this machine. Run `install` again to finish; nothing is lost. To answer without being asked, as scripts and agents must:

```bash
100xprism-factory install --portal https://<portal>     # or: install --local
```

Add `--database postgres` if your Factory uses Postgres.

| Case | What to do |
|---|---|
| A second machine of yours | Same steps, approved with the same account. **Give each machine its own name**: two with the same name under one account mix their data. |
| Set the name (before `login`) | `mkdir -p ~/.config/prism-ledger && echo work-laptop > ~/.config/prism-ledger/host` |
| No browser (a server) | Add `--device-code`, then type the printed code at `https://<portal>/connect` |
| Linux | `service install` prints two cron lines; add them with `crontab -e` |
| Windows | Not supported: the scanner needs macOS or Linux |
| Two people on one Mac | Separate macOS logins; the second runs `prism-ledger service install --port 8767` |

## Invite a person

1. **Admin:** add their email under **Allowlist**, or skip this and approve them under **Members** after they sign in.
2. **They** open the portal and choose **Continue with Google**.
3. **They** connect their machines with the steps above, approving with **their own** account.

People see only their own data; admins can see everyone's. Admins need two-step sign-in before they can approve anyone.

**Before the first person joins:**

- Rotate the database owner's password, and remove `PRISM_LEDGER_DATABASE_URL` from machines that upload through the portal.
- Take a database backup (see [Backups](portal-deploy.md#6-backups)).
- If the Google app is still in "Testing" in Google Cloud, add them as a test user or publish the app.
- Keep people on Google sign-in until Supabase has custom SMTP; its built-in sender does not deliver to people outside the project's team.

## Check, fix, disconnect

```bash
prism-ledger service status                          # "collect" is loaded and "last_exit" is "0"
tail -20 ~/.local/share/prism-ledger/collect.log     # why an upload failed
```

| Symptom | Fix |
|---|---|
| Connected, but no regular uploads | `prism-ledger service install` |
| `Your portal account is not active yet` | Ask an admin to approve you under **Members**, then run `login` again |
| `The portal no longer accepts this machine's token` | Run `login` again |
| The request expired (10 minutes) | Run `login` again |

To disconnect a machine, choose **Revoke** on the portal's **Machines** page and run `prism-ledger logout` on it. Data it already sent stays.

## Related

- [Factory README](../README.md) and [configuration](CONFIGURATION.md#where-usage-history-lives): the one-stop installer and where usage history can live
- [prism-ledger README](../prism-ledger/README.md) and [design](../prism-ledger/docs/DESIGN.md#hosted-portal): what is collected, and what never leaves the machine
- [Deploying the portal](portal-deploy.md) and its [design and security model](hosted-portal-prd.md)
- [100xPrism](https://github.com/rajitsaha/100xprism): the AI coding workflows that Factory's installer also sets up
