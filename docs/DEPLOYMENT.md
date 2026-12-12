# Putting Avalanche on a public web server

## Recommendation

**One small Linux server running `deploy/docker-compose.yml`.** The app needs a long-running API, a job worker and
PostgreSQL, and the site serves a research group and occasional guests, so one machine is enough. "Serverless" and
app-platform hosting cost more for this and fit the worker badly.

Where, in order of preference:

1. **A virtual machine from your university or institute**, with a name under its domain. Usually free or cheap,
   the address looks authoritative, and someone else looks after the network. Ask for: Ubuntu 24.04 LTS, 4 vCPU,
   8 GB, 80 GB disk, ports 80 and 443 open to the internet, outbound HTTPS. Check its rules for public services.
2. **Hetzner Cloud** (Germany, Finland; also US and Singapore): the cheapest of the large providers.
3. **DigitalOcean** (many regions): costs more, simple, and easy to get an account on.

### Rough costs

Prices were found by web search on 2026-12-13, not checked against a live order page. Check before buying.

| Item | Hetzner | DigitalOcean |
|---|---|---|
| Server, 4 vCPU / 8 GB | CX33 about €8.50, or CAX21 (Arm) about €10.50 a month | US$48 a month |
| Server, 2 vCPU / 4 GB (enough to start) | less than the above | US$24 a month |
| Provider's server backups | about 20% of the server | 20% (weekly) or 30% (daily) |
| Off-site copy of the database dumps | a few euros a month, or free on institute storage | the same |
| Domain name | about €10 to €20 a year (free under an institute domain) | the same |
| HTTPS certificate | free (Let's Encrypt, automatic) | free |

So roughly **€10 to €15 a month on Hetzner**, **US$30 to US$65 on DigitalOcean**, excluding tax. Hetzner raised its
prices twice in 2026 and, according to some reports, has at times not offered some server types to new orders.

- The Arm server (CAX) has not been tried: this image has only been built for x86. Prefer an x86 plan.
- Measured in the local test: about 700 MB in use (app 215 MB, worker 300 MB during one fit, database 85 MB, proxy
  17 MB). Two jobs at once and the image build need more, hence 4 GB as the minimum.

Sources: [Hetzner price changes](https://northflank.com/blog/hetzner-cloud-server-price-increases),
[Hetzner plans](https://stackrates.ai/hosting/hetzner/),
[DigitalOcean droplets](https://www.digitalocean.com/pricing/droplets),
[DigitalOcean backups](https://docs.digitalocean.com/products/backups/details/pricing/).

## What runs

```
internet ──443──> proxy (Caddy: HTTPS, headers) ──> avalanchedb (dashboard :8050, API :8000) ──> db (PostgreSQL)
                                                    worker (fetch, fit, ingest jobs) ─────────> db, SIMBAD, VizieR
                                                    backup (daily pg_dump), migrate (schema, then exits)
```

- Only the proxy publishes ports (80, 443). The database is on an internal network with no way in or out.
- The app signs in to PostgreSQL as a role that cannot change the schema; web requests read through a role that
  cannot write.
- Every secret is in one env file outside the repository.
- The API is not published unless `AVALANCHE_PUBLIC_API=on` (then it is at `https://<domain>/api/`).
- `AVALANCHEDB_PUBLIC=1`: the app refuses to start without a signing key and an account, never gives a visitor
  administrator rights for lack of accounts, sends cookies over HTTPS only, and limits requests per address.

## Steps

### 1. The server

Create it with your SSH key (no password logins). At the provider's firewall allow inbound **22** (from your own
addresses if possible), **80**, **443** TCP and **443** UDP, nothing else. Use that firewall rather than `ufw`:
Docker's published ports bypass `ufw`. Then, on the server:

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y unattended-upgrades git
```

Install Docker Engine and the Compose plugin from Docker's own instructions (<https://docs.docker.com/engine/install/>).

### 2. The name

Make a DNS `A` record (and `AAAA` if the server has IPv6) for the site, e.g. `disks.example.org`, pointing at the
server. The certificate is only issued once the name resolves to the server.

### 3. Code and secrets

```bash
git clone https://github.com/<owner>/avalanche.git
cd avalanche
sudo python3 scripts/make_production_env.py /etc/avalanche/avalanche.env --domain disks.example.org
```

Keep a copy of that file in a password manager. For the commands below:

```bash
alias av='sudo docker compose -f ~/avalanche/deploy/docker-compose.yml --env-file /etc/avalanche/avalanche.env'
```

Edit the file (`sudo nano /etc/avalanche/avalanche.env`) for the optional settings, such as `ADS_API_TOKEN`, or
`AVALANCHEDB_VIZIER_SERVER` if the server can reach the CDS in Strasbourg.

### 4. Move the data from your own machine

On your machine (PowerShell). The dump holds your accounts' password hashes: delete it after the move.

```powershell
docker exec dust_cloud-db-1 pg_dump -U avalanchedb -Fc -f /tmp/move.dump avalanchedb
docker cp dust_cloud-db-1:/tmp/move.dump move.dump
docker exec dust_cloud-db-1 rm /tmp/move.dump
scp move.dump you@disks.example.org:
```

On the server, into the new, empty database (before anything else has started):

```bash
av build
av up -d --wait db
av cp ~/move.dump db:/tmp/move.dump
av exec -T db pg_restore -U avalanchedb --no-owner --no-privileges -d avalanchedb /tmp/move.dump
av exec -T db rm /tmp/move.dump && rm ~/move.dump
```

Do not use PowerShell's `>` to save a dump: it damages binary files.

Machine-read paper tables that are not yet in `config/papers/` live in `data/papers/`. To take them, copy that folder
to the server (`scp -r data/papers you@server:`) and then:

```bash
sudo docker run --rm -v avalanche_appdata:/data -v ~/papers:/from:ro postgres:17-alpine \
  sh -c 'cp -r /from /data/papers && chown -R 10001:10001 /data/papers'
```

### 5. An account, then start

Make the first account **before** starting: a public server refuses to start without one. It asks for a password
(10 characters or more; use a long generated one).

```bash
av run --rm avalanchedb python -m avalanchedb.auth add-user <name> admin
av up -d
av ps
```

If you brought your accounts over, check them with `av run --rm avalanchedb python -m avalanchedb.auth list-users`,
and disable or re-set any that were made for testing.

### 6. Check it

- `https://disks.example.org` loads with a valid certificate; `http://` redirects to it.
- As a guest: a star page, and the sample page with a survey.
- Sign in, then run "Re-fit SED" on one star: it finishes, so the worker is working.
- `av logs proxy` and `av logs avalanchedb` show no errors.
- From another machine, ports 5432, 8000 and 8050 do not answer.
- Point a free uptime monitor at the site so that you hear when it is down.

## Looking after it

| Task | Command |
|---|---|
| Update the code | `git pull && av up -d --build` (the schema is migrated first; take a backup before) |
| Logs | `av logs -f avalanchedb worker proxy` (failed sign-ins are logged with the address) |
| Accounts | `av run --rm avalanchedb python -m avalanchedb.auth set-password / disable-user / list-users` |
| Back up now | `av exec backup sh /backup_postgres.sh` |
| Security updates | `sudo apt upgrade`; update the pinned image digests and `uv lock` every month or two |

**Backups.** The `backup` service writes a dump a day to `/var/backups/avalanche` and keeps 14. A backup on the same
server is not a backup: copy that folder elsewhere every day (`rclone` or `restic` to institute or object storage, as
a root cron job), and try a restore once. To restore over the running database:

```bash
av stop proxy avalanchedb worker
av cp /var/backups/avalanche/<file>.dump db:/tmp/restore.dump
av exec -T db pg_restore -U avalanchedb --clean --if-exists --no-owner --no-privileges -d avalanchedb /tmp/restore.dump
av up -d
```

**Changing secrets.** A new `AVALANCHEDB_SECRET_KEY` (then `av up -d`) signs everyone out. Database passwords are set
when the database is first made: to change one, run `av exec db psql -U avalanchedb`, then `\password <role>`
(`avalanchedb`, `avalanchedb_app` or `avalanchedb_readonly`), put the same value in the env file and `av up -d`.

**Reading papers** on the server is off. To turn it on: `INSTALL_CLAUDE_CODE=1`, `ANTHROPIC_API_KEY=...` and
`AVALANCHEDB_CLAUDE_USE_API_KEY=1` in the env file, then `av up -d --build`. Use an API key, not a personal Claude
login, for a service that other people use. Or keep reading papers on your own machine and commit the checked tables.

**A CDN or second proxy** (such as Cloudflare) in front would make every visitor appear to come from its addresses,
so they would share one request limit. Configure Caddy's `trusted_proxies` first.

## Security: what remains

Accepted for now, roughly most important first:

1. **Not yet tried on a real server.** The stack was run with Docker Desktop on Windows: HTTPS with Caddy's local
   certificate, not a Let's Encrypt one, and no Linux host.
2. **Backups stay on the server** until you set up the off-site copy. Dumps are not encrypted.
3. **No scan of dependencies for known vulnerabilities** has been run, and nothing updates the pinned images.
4. **No two-factor sign-in**, and users cannot change their own password (an administrator does it).
5. **Signing out does not revoke the session token**, which lasts 12 hours. Changing or disabling the account does.
6. **API tokens do not expire.** Remove an entry from `AVALANCHEDB_API_TOKENS` to revoke it.
7. **Limits are modest**: kept in memory (reset on restart), no defence against a distributed flood. A guest's sample
   request costs about 0.3 s of processor time. Guessing spread over many addresses can lock a known account name out
   for five minutes.
8. The content security policy allows inline scripts and styles, because Dash needs them.
9. Text in a downloaded CSV is not protected against spreadsheet formulas (the text comes from SIMBAD and
   administrators).
10. Anyone with Docker access on the server can read the secrets. Keep that to administrators.

## Before making it public: not about security

- **Licence.** The repository has none, so others may not reuse the code.
- **Data acknowledgements.** SIMBAD, VizieR, Gaia and the other archives ask to be acknowledged, and the site should
  cite the surveys it shows. There is no "About" page yet.
- **Unchecked values become public**: machine-read paper tables, and the fits listed under Limitations in the README
  (some faint cool stars show fractional luminosities above 1).
- **Privacy**: the site stores only account names and password hashes, and sets one sign-in cookie. Ask your
  institution whether it needs a privacy notice (the logs hold visitors' addresses).
