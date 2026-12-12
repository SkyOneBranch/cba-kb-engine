# Oracle Production Deployment Guide (`cba-kb-engine v2.5.7`)

This directory contains cleanroom templates for deploying `cba-kb-engine` on Oracle Linux / Ubuntu with Caddy HTTPS, loopback-only MCP (`127.0.0.1:8787`), kernel-level `RENAME_EXCHANGE` atomic directory swaps on `/opt/cba-kb/instance/runtime/engine_current`, and shared shard attestation.

## 1. Environment & Attestation Key (`/etc/cba-kb/`)

Create `/etc/cba-kb/shard_attestation.key` (`chmod 0600`, owned by `cbakb:cbakb`) and `/etc/cba-kb/mcp.env` (`chmod 0600`):

```ini
CBA_KB_SHARD_ATTESTATION_KEY_FILE=/etc/cba-kb/shard_attestation.key
CBA_KB_MCP_ACL_PATH=/etc/cba-kb/mcp_acl.json
CBA_KB_MCP_ADMIN_CREDENTIAL=<ADMIN_CREDENTIAL_PLACEHOLDER>
CBA_KB_DEMAND_LEDGER=/opt/cba-kb/instance/logs/demand_ledger.jsonl
CBA_KB_APPROVED_RUNTIME_DIR=/opt/cba-kb/instance/runtime/approved
```

Both `cba-kb-mcp.service` and `cba-kb-engine-refresh.service` run as `cbakb:cbakb` and share `CBA_KB_SHARD_ATTESTATION_KEY_FILE` so hot-reloaded shards always verify with `audited_shards == True`.

## 2. Atomic Output Directory (`engine_current`) & Caddy Permissions

`/opt/cba-kb/instance/runtime/engine_current` MUST be a real directory (never a symlink) so `refresh-instance-shards` can execute kernel-level `renameat2(..., RENAME_EXCHANGE)` atomic swaps while preserving rollback/ratchet baselines.

`refresh-instance-shards` sets `0751` on `engine_current` (traverse-only for other users), `0700` on `shards/` and `staging/`, and `0755`/`0644` on `public_site/` so an independent `caddy` service user can serve static public HTML without reading internal shards.

## 3. Caddy HTTPS Reverse Proxy

Replace `<ORACLE_PUBLIC_HOST>` in `Caddyfile.template` with your domain or `<PUBLIC_IP>.sslip.io` and install to `/etc/caddy/Caddyfile`. Public access to `/internal/*` is explicitly blocked with `403`.

## 4. Event-Driven `OnSuccess` Chain & Fallback Timer Windows

`cba-kb-engine-refresh.service` dereferences `/opt/cba-kb/instance/runtime/approved/current`, refreshes `/opt/cba-kb/instance/runtime/engine_current` with `--history-dir /opt/cba-kb/instance/seed_v260_history --production-floors`, triggers `/internal/reload-shards` + `/healthz`, and declares `OnSuccess=cba-kb-research-agent.service` to chain downstream briefing execution automatically. `cba-kb-engine-refresh.timer` provides anti-collision fallback windows at `00:10:00`, `03:35:00`, and `09:05:00 Asia/Shanghai`.
