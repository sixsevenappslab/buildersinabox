---
name: deploy-ops
description: "Deployment reference card for your projects. Docker, Firebase, PM2 commands. Health checks, rollbacks, monitoring."
disable-model-invocation: true
---

# Deploy Ops

## Deployment Matrix

Keep a matrix like this for your own projects in a project doc or the
project's agent context file (CLAUDE.md / AGENTS.md) — one row per deploy
target, with the exact commands. Example:

| Project | Directory | Deploy | Verify | Rollback |
|---------|-----------|--------|--------|----------|
| **my-api** (Docker) | `projects/my-api/` | `docker compose build && docker compose up -d` | `curl -s localhost:8080/health` | `docker compose down && git checkout HEAD~1 && docker compose up -d` |
| **my-site** (Firebase) | `projects/my-site/` | `npm run build && firebase deploy --only hosting` | Load the site, check Firebase console | `firebase hosting:rollback` |
| **my-worker** (PM2) | `projects/my-worker/` | `git pull && npm ci && pm2 reload my-worker` | `pm2 show my-worker` | `git checkout HEAD~1 && npm ci && pm2 reload my-worker` |

If a project isn't in the matrix yet, work out the commands once and add the row.

## Health Checks

```bash
# Single service
curl -sf localhost:<port>/health && echo "OK" || echo "DOWN"

# All your services at a glance (adapt the list to your stack)
for svc in "my-api:8080" "my-frontend:3000"; do
  name="${svc%%:*}"; port="${svc##*:}"
  curl -sf "localhost:$port/health" > /dev/null 2>&1 \
    && echo "OK   $name ($port)" \
    || echo "FAIL $name ($port)"
done

# All listening ports
netstat -tlnp 2>/dev/null | grep LISTEN
```

## Docker Monitoring

```bash
# Running containers with ports
docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

# Logs (last hour)
docker logs --tail 100 --since 1h <container>

# Resource usage
docker stats --no-stream

# Restart a crashed container
docker compose -f <project>/docker-compose.yml restart <service>
```

## Firebase Commands

```bash
firebase use <project-alias>            # Select target project first
firebase deploy --only hosting          # Deploy hosting only
firebase deploy --only functions        # Deploy functions only
firebase hosting:rollback               # Roll back the last hosting release
firebase login --reauth                 # When deploy fails with auth errors
```

## PM2 Commands

```bash
pm2 list                        # All processes
pm2 logs <app>                  # Live logs
pm2 logs <app> --lines 100      # Last 100 lines
pm2 reload <app>                # Graceful restart (zero downtime)
pm2 monit                       # Real-time monitor
```

## Post-Deploy Verification

Verify every deploy before declaring it done:

1. **Service running:** `docker compose ps | grep -E "Up|running"` or `pm2 list | grep online`.
2. **No crash loops:** check restart count (`docker ps --format "{{.Names}}\t{{.Status}}"`) and recent errors (`docker logs --tail 30 <container> 2>&1 | grep -iE "error|exception|traceback|fatal"`).
3. **Endpoint health:** `curl -s -o /dev/null -w "%{http_code}" http://localhost:<port>/health` and `curl -s http://localhost:<port>/api/status | python3 -m json.tool`.
4. **Logs clean:** confirm startup lines (`docker logs --tail 30 <container>`) and zero new error spikes (`docker logs --since 2m <container> 2>&1 | grep -c "ERROR"`).
5. **Connectivity:** confirm database access and reachable external dependencies from inside the runtime environment.

### Quick Verify Script

```bash
SERVICE="<container>"
echo "=== Status ===" && docker ps --filter name="$SERVICE" --format "{{.Status}}" && \
echo "=== Recent Errors ===" && docker logs --tail 50 "$SERVICE" 2>&1 | grep -iE "error|exception|fatal" | tail -5 && \
echo "=== Last Log Lines ===" && docker logs --tail 10 "$SERVICE"
```

### Red Flags

- `Restarting` status — crash loop, inspect logs first.
- `ModuleNotFoundError` — missing dependency; rebuild with `--no-cache`.
- `Permission denied` — file ownership/permissions mismatch in container.
- `Connection refused` — dependent service not ready; check startup order.
- No recent log output — process may be hung.

### Rules

- Always verify after deployment; never assume success from a build or exit code alone.
- Read logs before reporting success and fix errors before marking the task complete.
- For user-facing services, verify from the user's perspective (browser or phone) when possible.

## Rollback Decision

| Signal | Action |
|--------|--------|
| Health check fails immediately | Rollback now |
| Error rate > 5% in first 5 min | Rollback now |
| Restart loop detected | Rollback + investigate |
| Minor non-blocking errors | Monitor, fix forward |
