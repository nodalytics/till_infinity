#!/usr/bin/env bash
# Deploy the dashboard. **This script must never touch the trading container.**
#
# It runs on the same two-core host as the live desk, so every decision here is
# about staying out of its way:
#
# * it operates on exactly one container name and refuses any other;
# * it never calls `docker stop`, `rm`, `restart` or `kill` on a name it did
#   not create, and the guard below is the only place a name is resolved;
# * it bounds CPU, memory and block IO so a dashboard request cannot take
#   cycles the desk needs - `tis-research-jobs-starve-the-service` is a
#   measured outage on this box from exactly that;
# * it publishes to **loopback only**. The dashboard shows a live account's
#   positions and P&L and there is no client authentication in front of it, so
#   reaching it means an SSH tunnel and that is deliberate.
#
# `deploy.yml` excludes `ui/**` and this is invoked by `deploy-web.yml`, so
# the two pipelines never fire for the same commit.
set -euo pipefail

IMAGE="${IMAGE:?set IMAGE}"
TAG="${TAG:-latest}"
NAME="till-web"
DATA="${DATA:-/home/ubuntu/till-data}"

#: Published on loopback only. 127.0.0.1 is not a default to be overridden
#: casually: binding this to 0.0.0.0 publishes an unauthenticated view of a
#: live account to the network.
BIND="${BIND:-127.0.0.1}"
PORT="${PORT:-3000}"

# **The guard, before anything destructive.** A typo in NAME that resolved to
# the trading container would stop the desk, and this script's whole premise is
# that it cannot.
if [[ "$NAME" != "till-web" ]]; then
  echo "refusing: this script deploys till-web and nothing else" >&2
  exit 1
fi

echo "==> pulling $IMAGE:$TAG"
docker pull "$IMAGE:$TAG"

# Two cores, shared with the desk, whose own deploy claims 90% of them as a
# limit. A dashboard is idle between requests and must stay that way under
# load, so a quarter of one core is the ceiling and the block-IO weight is
# floored: the journal it reads is a 3.8GB file on the same disk the desk
# writes to, and starving that disk is the failure this is sized to avoid.
CPUS="${CPUS:-0.25}"
#: **1g, because 384m was not enough to import the API at all.**
#:
#: `uvicorn till_infinity.node.api.main:app` pulls 92 `till_infinity` modules including
#: nautilus and pandas, and at 384m the kernel killed it mid-import every
#: time - `dashboard: line 24: 7 Killed` in the logs, then `wait -n` took Next
#: down with it, and `--restart unless-stopped` turned that into a loop: **73
#: restarts**, with the page serving a 502 throughout. Measured 325MB resident
#: once it is up, so this is roughly a factor of three of headroom for the
#: journal reads on top. The instance has 3.8GB and the desk's own container
#: is limited to 2.6GB of it and uses 295MB.
MEMORY="${MEMORY:-1g}"
BLKIO="${BLKIO:-100}"
#: Relative weight under contention; the desk runs at the default 1024.
SHARES="${SHARES:-128}"

# **The settings the panels read, and nothing else from the desk's env file.**
# That file holds broker credentials, and the dashboard holds none, so only
# these keys are copied: without them the daily-limit panel has no fraction
# and the caps read the code's defaults instead of the desk's.
ENV_FILE="${ENV_FILE:-/home/ubuntu/till.env}"
KEYS='^(TRADING_VENUES|TRADING_DAILY_LOSS_FRACTION|TRADING_MAX_POSITIONS|TRADING_MAX_PER_SYMBOL|TRADING_MAX_CURRENCY_EXPOSURE|TILL_DASHBOARD_SECRET)='
SUBSET="$(umask 077 && mktemp)"
trap 'rm -f "$SUBSET"' EXIT
if [[ -r "$ENV_FILE" ]]; then
  grep -E "$KEYS" "$ENV_FILE" > "$SUBSET" || true
fi
echo "==> passing $(cut -d= -f1 "$SUBSET" | tr '\n' ' ')from $ENV_FILE"

echo "==> replacing $NAME (cpus=$CPUS shares=$SHARES memory=$MEMORY bind=$BIND:$PORT)"
docker stop -t 15 "$NAME" >/dev/null 2>&1 || true
docker rm -f "$NAME" >/dev/null 2>&1 || true

docker run -d \
  --name "$NAME" \
  --restart unless-stopped \
  --cpus "$CPUS" \
  --cpu-shares "$SHARES" \
  --memory "$MEMORY" \
  --memory-swap "$MEMORY" \
  --blkio-weight "$BLKIO" \
  --pids-limit 256 \
  --security-opt no-new-privileges \
  --cap-drop ALL \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  -p "$BIND:$PORT:3000" \
  `# The host-side publish address, which is what decides exposure. The`\
  `# container binds 0.0.0.0 so the published port can reach it at all.`\
  -e TILL_WEB_BIND="$BIND" \
  --env-file "$SUBSET" \
  -e TILL_JOURNAL_DB="${TILL_JOURNAL_DB:-/data/journal/journal.db}" \
  -v "$DATA:/data:ro" \
  "$IMAGE:$TAG" >/dev/null

# **Running is not healthy.** `--restart unless-stopped` keeps a container that
# exits immediately in a restart loop, and `State.Running` reads true while it
# is in backoff - the desk's own deploy script records that trap at length.
echo "==> waiting for health"
for _ in $(seq 1 30); do
  state="$(docker inspect -f '{{.State.Health.Status}}' "$NAME" 2>/dev/null || echo starting)"
  restarts="$(docker inspect -f '{{.RestartCount}}' "$NAME" 2>/dev/null || echo 0)"
  if [[ "$state" == "healthy" ]]; then
    echo "==> $NAME healthy on $BIND:$PORT"
    exit 0
  fi
  if [[ "${restarts:-0}" -gt 2 ]]; then
    echo "refusing: $NAME has restarted $restarts times" >&2
    docker logs --tail 40 "$NAME" >&2 || true
    exit 1
  fi
  sleep 5
done

echo "refusing: $NAME did not become healthy" >&2
docker logs --tail 40 "$NAME" >&2 || true
exit 1
