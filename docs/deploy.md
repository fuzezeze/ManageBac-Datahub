# Deploy

Production is one ECS in Hong Kong and, once created, a private RDS MySQL 8 in the same VPC. `docker-compose.yml` is the local stack: it starts MySQL, uses dev passwords, and runs the admin UI with `npm run dev`. Do not use `docker compose up` as production.

Checked from the instance on 2026-12-07 16:28 (Hong Kong).

## Provisioned

| | |
| --- | --- |
| ECS | `ecs.g8y.large`, 2 vCPU, 8 GiB, system disk ESSD 40 GiB PL0, released with the instance |
| Image | Alibaba Cloud Linux 4.0.8 (OpenAnolis), `aarch64` |
| Place | China Hong Kong, zone B, VPC `ycishk-mbdatahub`, vSwitch `ycishk-mbdatahub-sw1` |
| Hostname | `iZj6ci7dldl5ue013mru9vZ` |
| Private address | `192.168.0.103` on `eth0` |
| Login | Key pair `ycishk-mbdatahub`, user `root`, no password |
| EIP | Name `ycishk-mbdatahub`, address `47.76.57.198`, bound to this ECS |

The EIP is BGP (multi-line), pay-by-traffic through CDT, with a 50 Mbps peak. The peak is a cap. Outbound bytes are what is billed. Pulling ManageBac is inbound. Dashboard and Internal API responses are outbound. This address is the ManageBac egress and the long-term origin for the dashboard and Internal API. Put a domain and WAF in front: the domain CNAMEs to the WAF, and the WAF origin is `47.76.57.198`. The EIP can move to a new ECS or a load balancer later without changing that origin.

From the operator Mac, `~/.ssh/config` has `Host ycishk-mbdatahub` with `IdentityFile ~/.ssh/ycishk-mbdatahub.pem` (mode `400`). `ssh ycishk-mbdatahub` logs in as `root`. Aliyun will not issue this private key again. On 2026-12-07 that Mac's egress `220.241.214.251` reached TCP 22. Restrict 22 to the office egress and remove 3389. Leave ICMP if you want it. Do not open HTTP or 3306. Open 443 only for the WAF return ranges. If a school system calls the Internal API on this EIP directly, add that system's egress addresses too.

Docker is not installed yet. The disk is 40 GiB with about 34 GiB free. Build the image on this ECS. Do not copy an amd64 image from a laptop.

## RDS

Not created yet. Use MySQL 8.0, high availability, 2 vCPU, 4 GiB, 100 GiB, same zone, no public address. The allowlist is `192.168.0.103` only, not the EIP. The pay-as-you-go public-traffic option must not turn on a public endpoint.

Both attendance feeds, with raw responses kept forever, write on the order of 1–4 GiB a day and fill 100 GiB in about a month. Turn on storage auto-expand before the scheduler, or leave class attendance off. Class attendance on an hourly 7-day lookback takes about 61 minutes, so the next hour overlaps. A larger machine does not fix that.

## Install

1. Install Docker on the ECS. Put the repo on the machine and, from the repo root, run `docker build -t managebac-hub .`.
2. With a high-privilege MySQL account, run `scripts/init-mysql.sql`. It creates `hub_raw`, `hub_core`, `hub_ops`, `hub_analytics`, and six users. Change the `*_dev` passwords immediately. `hub_migrate` needs `GRANT OPTION` for the first migration. Revoke that after migrate.
3. Download the Aliyun RDS CA and set `DATABASE_SSL_CA`. The six URLs use the matching accounts: migrate `hub_migrate`, worker and scheduler `hub_sync`, internal API `hub_api`, credential lookup `hub_auth`, admin API `hub_admin`, analytics read-only `hub_analytics`. Host is the RDS private address, port 3306. Follow `.env.example` for the database name in each URL (the first five default to `hub_ops`, analytics uses `hub_analytics`).
4. Copy `.env.example` to `.env` on the server. Set at least:
   - `APP_ENV=production`
   - `CURSOR_SECRET` to a long random string
   - `ADMIN_EMAIL` and `ADMIN_PASSWORD` to the school admin, not the sample values
   - `MB_AUTH_MODE=oauth` (production rejects `fixture` unless `MB_ALLOW_FIXTURE=true`)
   - `MB_API_BASE_URL=https://api.managebac.com`, `MB_API_PREFIX=/v2p3`, and the OAuth client id and secret
   - `COOKIE_SECURE=true` and `TRUST_PROXY=true` once nginx terminates HTTPS
   - `CORS_ORIGINS` to the admin UI origin
   - `RAW_RETENTION_DAYS` and `AUDIT_RETENTION_DAYS` left empty. Empty means keep raw ManageBac responses and audit logs permanently.
5. Run migration once. Do not run `hub seed`. Seed ticks and drains immediately, which starts a real sync. Command: `docker run --rm --env-file .env managebac-hub alembic upgrade head`. The API creates the first platform admin from `ADMIN_EMAIL` / `ADMIN_PASSWORD` on startup, and leaves an existing email unchanged.
6. Start three containers from that image, each with `--env-file .env` and a restart policy:
   - API: the image default, `uvicorn hub.web.app:app` on `0.0.0.0:8000`
   - Worker: `python -m hub worker`
   - Scheduler: `python -m hub scheduler`. Once it is up it enqueues whatever schedules are stored, and the worker starts calling ManageBac.
7. The admin UI is not served by the API process. In `apps/admin`, run `npm ci && npm run build`. Serve `dist` with nginx. Proxy `/admin/api`, `/api`, `/health`, and `/ready` to `127.0.0.1:8000`. The Vite proxy exists only for `npm run dev`.

## Check

- `GET /health` returns ok and does not touch the database.
- `GET /ready` returns ready and only runs `SELECT 1`.
- Sign in with the new admin.
- RDS has no public 3306 rule.

Still open: the first attendance date, whether class attendance stays on, and whether the admin login stays a local password or later moves to OIDC.
