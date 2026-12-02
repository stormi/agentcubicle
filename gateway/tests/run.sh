#!/bin/bash
# Integration tests of the agentcubicle SSH gateway (see docs/DESIGN.md,
# "SSH gateway").
#
#   gateway/tests/run.sh
#
# Sets up everything it needs (target containers running sshd, misbehaving
# targets, the gateway, agent containers), runs every case, prints PASS or
# FAIL for each, exits non-zero if any failed, and removes its containers,
# images and directories when it ends, whether the cases passed or not.
#
# The engine is chosen as agentcubicle chooses it: AGENTCUBICLE_ENGINE, else
# podman, else docker. It uses its own config, state and runtime directories
# and its own gateway container, never the user's ~/.config/agentcubicle/ssh,
# keys or running gateway.

# Agent scripts are written in single quotes on purpose: they run in the agent.
# shellcheck disable=SC2016

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
GW_SRC="$(dirname "$HERE")"
REPO="$(dirname "$GW_SRC")"
AC="$REPO/agentcubicle"

ENGINE="${AGENTCUBICLE_ENGINE:-}"
if [[ -z "$ENGINE" ]]; then
  if command -v podman >/dev/null 2>&1; then ENGINE=podman
  elif command -v docker >/dev/null 2>&1; then ENGINE=docker
  else echo "run.sh: no container engine found" >&2; exit 1
  fi
fi

P="acgwt$$"                       # prefix of everything this run creates
WORK="$(mktemp -d "${TMPDIR:-/tmp}/acgwtest.XXXXXX")"
CFG="$WORK/config"                # stands for ~/.config/agentcubicle/ssh
STATE="$WORK/state"               # stands for ~/.local/state/agentcubicle/ssh
RUNDIR="$WORK/run"                # stands for $XDG_RUNTIME_DIR/agentcubicle/ssh-gateway
SYNC="$WORK/sync"
OUT="$WORK/out"
mkdir -p "$CFG/keys" "$STATE" "$RUNDIR/agents" "$RUNDIR/grants" "$RUNDIR/locks" "$SYNC" "$OUT"
chmod 700 "$CFG/keys"

LOCALHOST=""
[[ "$ENGINE" == podman ]] && LOCALHOST="localhost/"
GW_IMG="${LOCALHOST}$P-gateway"
TARGET_IMG="${LOCALHOST}$P-target"
AGENT_IMG="${LOCALHOST}$P-agent"
MAIN_IMG="${LOCALHOST}agentcubicle"
# The ac- prefix puts it in the pickers and in cleanup, like the real one.
GW="ac-$P-gw"
# Test hooks of the agentcubicle script: its gateway image, container and
# directories get this run's names, so the user's are never touched.
export AGENTCUBICLE_TEST_GATEWAY_IMAGE="$P-gateway"
export AGENTCUBICLE_TEST_GATEWAY_NAME="$GW"
export AGENTCUBICLE_TEST_GATEWAY_DIR="$WORK"
export AGENTCUBICLE_NO_UPDATE_CHECK=1
export AGENTCUBICLE_ENGINE="$ENGINE"

PASSED=0
FAILED=0
FAILED_NAMES=()
declare -A LOCK_PIDS=()
declare -A PORTS=()

cleanup() {
  local ids pid
  for pid in "${LOCK_PIDS[@]}"; do kill "$pid" 2>/dev/null; done
  ids="$($ENGINE ps -aq --filter "label=acgwtest=$P" 2>/dev/null; $ENGINE ps -aq --filter "name=^ac-$P-" 2>/dev/null)"
  if [[ -n "$ids" ]]; then
    # shellcheck disable=SC2086
    $ENGINE rm -f $ids >/dev/null 2>&1
  fi
  $ENGINE image rm -f "$GW_IMG" "$TARGET_IMG" "$AGENT_IMG" >/dev/null 2>&1
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

pass() { echo "PASS  $1"; PASSED=$((PASSED + 1)); }
fail() {
  local name="$1" f
  echo "FAIL  $name"
  shift
  for f in "$@"; do
    if [[ -f "$f" ]]; then echo "      --- $(basename "$f")"; sed 's/^/      /' "$f" | head -n 30; fi
  done
  FAILED=$((FAILED + 1))
  FAILED_NAMES+=("$name")
}
# check NAME CONDITION...: PASS when the condition (a command) succeeds; on
# failure, prints the last captured output.
check() {
  local name="$1"
  shift
  if "$@"; then pass "$name"; else fail "$name" "$OUT/last.out" "$OUT/last.err" "$OUT/ctl.out" "$OUT/ctl.err"; fi
}
has() { grep -qF -- "$2" "$1"; }
hasnt() { ! grep -qF -- "$2" "$1"; }

# --- Images -----------------------------------------------------------------

build() {
  local tag="$1" ctx="$2"
  shift 2
  # -f: docker looks for a Dockerfile, podman also for a Containerfile.
  if ! $ENGINE build -q -t "$tag" -f "$ctx/Containerfile" "$@" "$ctx" >"$OUT/build.log" 2>&1; then
    cat "$OUT/build.log" >&2
    echo "run.sh: cannot build $tag" >&2
    exit 1
  fi
}

AGENT_UID=1000
[[ "$ENGINE" == docker ]] && AGENT_UID="$(id -u)"

echo "Engine: $ENGINE; building the test images ..."
# The agent image is the user's: built if missing (as CI does first), never
# removed. The gateway image is built by agentcubicle itself, under this
# run's name.
if ! $ENGINE image inspect "$MAIN_IMG" >/dev/null 2>&1; then
  "$AC" setup || { echo "run.sh: cannot build $MAIN_IMG" >&2; exit 1; }
fi
if ! "$AC" setup --gateway >"$OUT/setup1.out" 2>&1; then
  cat "$OUT/setup1.out" >&2
  echo "run.sh: agentcubicle setup --gateway failed" >&2
  exit 1
fi
mkdir -p "$WORK/target-ctx" "$WORK/agent-ctx"
cat >"$WORK/target-ctx/Containerfile" <<'EOF'
FROM docker.io/library/alpine:3.22
RUN apk add --no-cache openssh-server openssh-sftp-server rsync \
 && ssh-keygen -A \
 && adduser -D admin && echo 'admin:*' | chpasswd -e \
 && printf '%s\n' 'Port 22' 'HostKey /etc/ssh/ssh_host_ed25519_key' 'HostKey /etc/ssh/ssh_host_ecdsa_key' \
      'HostKey /etc/ssh/ssh_host_rsa_key' 'PermitRootLogin prohibit-password' 'PasswordAuthentication no' \
      'KbdInteractiveAuthentication no' 'AllowTcpForwarding yes' 'AllowAgentForwarding yes' \
      'AcceptEnv ACGW_*' 'Subsystem sftp /usr/lib/ssh/sftp-server' > /etc/ssh/sshd_config
CMD for u in root admin; do h=$(eval echo ~$u); mkdir -p $h/.ssh; printf '%s\n' "$AUTH_KEY" > $h/.ssh/authorized_keys; \
    chown -R $u $h/.ssh; chmod 700 $h/.ssh; chmod 600 $h/.ssh/authorized_keys; done; \
    if [ -n "$REGEN" ]; then rm -f /etc/ssh/ssh_host_*; ssh-keygen -A; fi; exec /usr/sbin/sshd -D -e
EOF
cat >"$WORK/agent-ctx/Containerfile" <<'EOF'
FROM docker.io/library/alpine:3.22
ARG AGENT_UID
RUN apk add --no-cache openssh-client netcat-openbsd rsync util-linux-misc coreutils \
 && (adduser -D -u "$AGENT_UID" agent || true) \
 && mkdir -p /etc/ssh/ssh_config.d \
 && printf 'Include /run/ac-ssh/ssh_config\n' > /etc/ssh/ssh_config.d/agentcubicle.conf
EOF
build "$TARGET_IMG" "$WORK/target-ctx"
build "$AGENT_IMG" "$WORK/agent-ctx" --build-arg "AGENT_UID=$AGENT_UID"

# --- Helpers ----------------------------------------------------------------

# The address at which a container on the default network reaches ports
# published on the host.
if [[ "$ENGINE" == podman ]]; then
  HOSTADDR=host.containers.internal
else
  HOSTADDR="$(docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}')"
fi

id_of() { printf %s "$1" | sha256sum | cut -c1-16; }

wait_until() {  # wait_until SECONDS COMMAND...
  local deadline=$((SECONDS + $1))
  shift
  until "$@"; do
    ((SECONDS < deadline)) || return 1
    sleep 0.2
  done
}

gw_ping() { $ENGINE exec "$GW" gatewayctl ping >/dev/null 2>&1; }
start_gateway() { "$AC" gateway start >"$OUT/last.out" 2>"$OUT/last.err" && gw_ping; }
stop_gateway() { "$AC" gateway stop >"$OUT/last.out" 2>"$OUT/last.err" && gw_gone; }
gw_gone() { [[ -z "$($ENGINE ps -aq --filter "name=^$GW\$")" ]]; }
gwctl() { $ENGINE exec "$GW" gatewayctl "$@" >"$OUT/ctl.out" 2>"$OUT/ctl.err"; }

# hold_lock CONTAINER: what a run does, holding locks/<id>.lock in the background.
hold_lock() {
  local lock
  lock="$RUNDIR/locks/$(id_of "$1").lock"
  # One process holds the lock, so killing it releases the lock (flock(1)
  # would leave its child holding it).
  (exec 9>>"$lock" && flock 9 && exec sleep 100000) &
  LOCK_PIDS[$1]=$!
  wait_until 5 lock_held "$lock"
}
lock_held() { ! flock -n "$1" true; }
release_lock() {
  [[ -n "${LOCK_PIDS[$1]:-}" ]] || return 0
  kill "${LOCK_PIDS[$1]}" 2>/dev/null
  wait "${LOCK_PIDS[$1]}" 2>/dev/null
  unset "LOCK_PIDS[$1]"
}
grant() {  # grant CONTAINER HOST...
  [[ -n "${LOCK_PIDS[$1]:-}" ]] || hold_lock "$1"
  gwctl grant "$@"
}

AGENT_USER_ARGS=(--user "$AGENT_UID:$AGENT_UID")
[[ "$ENGINE" == podman ]] && AGENT_USER_ARGS=("--userns=keep-id:uid=1000,gid=1000")
# agent CONTAINER SCRIPT: runs SCRIPT in an agent container that has the socket
# directory of CONTAINER's grant, as an agentcubicle run would. Output goes to
# $OUT/last.out and $OUT/last.err.
agent() {
  local dir
  dir="$RUNDIR/agents/$(id_of "$1")"
  mkdir -p "$dir"
  timeout 120 "$ENGINE" run --rm -i --label "acgwtest=$P" "${AGENT_USER_ARGS[@]}" --security-opt label=disable \
    -v "$dir:/run/ac-ssh:ro" -v "$SYNC:/sync" "$AGENT_IMG" sh -c "$2" \
    >"$OUT/last.out" 2>"$OUT/last.err" </dev/null
}

# start_target NAME [ENV...]: an sshd target, its port published on the host.
start_target() {
  local name="$1" port_arg="22"
  shift
  [[ -n "${PORTS[$name]:-}" ]] && port_arg="${PORTS[$name]}:22"
  # A port freed by a target just removed may take a moment to be free again.
  local try
  for try in 1 2 3 4 5 6 7 8 9 10; do
    $ENGINE run -d --rm --name "$P-$name" --hostname "$name" --label "acgwtest=$P" -p "$port_arg" \
      -e AUTH_KEY="$(cat "$WORK/test.pub")" "$@" "$TARGET_IMG" >/dev/null 2>"$OUT/target.err" && break
    $ENGINE rm -f "$P-$name" >/dev/null 2>&1
    ((try < 10)) || { cat "$OUT/target.err" >&2; return 1; }
    sleep 1
  done
  record_port "$name"
}
record_port() {  # record_port NAME [silent]: waits for the SSH banner, or an open port
  PORTS[$1]="$($ENGINE port "$P-$1" 22 | head -n1 | sed 's/.*://')"
  if [[ "${2:-}" == silent ]]; then
    wait_until 15 port_open "${PORTS[$1]}"
  else
    wait_until 15 ssh_banner "${PORTS[$1]}"
  fi
}
port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
ssh_banner() { [[ "$(timeout 2 bash -c 'exec 3<>"/dev/tcp/127.0.0.1/$1"; head -c 4 <&3' _ "$1" 2>/dev/null)" == SSH- ]]; }
forget() { "$AC" host forget "$1" >"$OUT/forget.out" 2>&1; }
stop_target() { $ENGINE rm -f "$P-$1" >/dev/null 2>&1; }

set_hosts() { printf '%s\n' "$@" >"$CFG/hosts"; }

# acrun CMD [OPTIONS...]: a real agentcubicle run in the test project, with
# AGENTCUBICLE_TEST_CMD running CMD in the agent container. Output in
# $OUT/last.out and $OUT/last.err; the project is /home/user/project there.
PROJ="$WORK/proj"
mkdir -p "$PROJ"
acrun() {
  local cmd="$1"
  shift
  (cd "$PROJ" && AGENTCUBICLE_TEST_CMD="$cmd" timeout 180 "$AC" opencode --new-project "$@") \
    >"$OUT/last.out" 2>"$OUT/last.err" </dev/null
}
# acrun_bg OUTFILE CMD [OPTIONS...]: the same in the background; $! is the
# agentcubicle process itself.
acrun_bg() {
  local out="$1" cmd="$2"
  shift 2
  (cd "$PROJ" && AGENTCUBICLE_TEST_CMD="$cmd" exec "$AC" opencode --new-project "$@") \
    >"$out" 2>&1 </dev/null &
}
has_grant() { [[ -e "$RUNDIR/grants/$(id_of "$1")" ]]; }
no_grant() { ! has_grant "$1"; }
# The grant comes before the engine client starts, and only the client keeps
# the run's lock once the script is gone: wait for the container as well.
ctr_running() { [[ -n "$($ENGINE ps -q --filter "name=^$1\$")" ]]; }
last_audit() { tail -n "${1:-50}" "$STATE/gateway.log"; }
gw_rss_kb() {  # largest VmRSS of a python process in the gateway, in kB
  $ENGINE exec "$GW" sh -c 'for s in /proc/[0-9]*/status; do grep -q "^Name:.*python" "$s" 2>/dev/null && grep VmRSS "$s"; done' \
    | awk '{ if ($2 > m) m = $2 } END { print m + 0 }'
}

# --- Fixtures ---------------------------------------------------------------

$ENGINE run --rm --label "acgwtest=$P" "${AGENT_USER_ARGS[@]}" -v "$WORK:/w" "$AGENT_IMG" \
  sh -c 'ssh-keygen -q -t ed25519 -N "" -C acgwtest -f /w/test && ssh-keygen -q -t ed25519 -N "" -f /w/other' \
  || { echo "run.sh: cannot generate keys" >&2; exit 1; }
mv "$WORK/test" "$CFG/keys/test"
mv "$WORK/other" "$CFG/keys/other"
cp "$CFG/keys/test" "$CFG/keys/loose"
chmod 600 "$CFG/keys/test" "$CFG/keys/other"
chmod 644 "$CFG/keys/loose"

start_target ta || { echo "run.sh: cannot start a target" >&2; exit 1; }
start_target tb
start_target tw
# A target that accepts TCP and never answers.
$ENGINE run -d --rm --name "$P-silent" --label "acgwtest=$P" -p 22 --entrypoint python3 "$GW_IMG" -c '
import socket, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("", 22)); s.listen(8)
conns = []
while True:
    conns.append(s.accept()[0])' >/dev/null
record_port silent silent
# A target that opens channels towards the gateway and sends host key updates.
$ENGINE run -d --rm --name "$P-evil" --label "acgwtest=$P" -p 22 -v "$HERE:/tests:ro" --security-opt label=disable \
  --entrypoint python3 "$GW_IMG" /tests/evil_target.py 22 >/dev/null
record_port evil

TA="root@$HOSTADDR:${PORTS[ta]}"
TB="root@$HOSTADDR:${PORTS[tb]}"
TW="root@$HOSTADDR:${PORTS[tw]}"

write_base_hosts() {
  set_hosts \
    "# name   user@address[:port]   options" \
    "xcp1     $TA   key=test hostkey=accept-new" \
    "vm1      $TA   key=test hostkey=accept-new" \
    "vm2      $TB   key=test hostkey=accept-new" \
    "adminb   admin@$HOSTADDR:${PORTS[tb]}   key=test hostkey=accept-new" \
    "warnh    $TW   key=test hostkey=warn" \
    "offh     $TW   key=test hostkey=off" \
    "pinh     $TB   key=test hostkey=pin" \
    "down     root@$HOSTADDR:1   key=test hostkey=accept-new" \
    "silent   root@$HOSTADDR:${PORTS[silent]}   key=test hostkey=accept-new" \
    "evil     root@$HOSTADDR:${PORTS[evil]}   key=test hostkey=accept-new" \
    "loose    $TA   key=loose hostkey=accept-new" \
    "nokey    $TA   key=missing hostkey=accept-new" \
    "wrongkey $TA   key=other hostkey=accept-new" \
    "broken   $TA   key=test"
}
write_base_hosts

echo "Running the unit tests ..."
if $ENGINE run --rm --label "acgwtest=$P" -v "$GW_SRC:/src:ro" --security-opt label=disable --entrypoint sh \
  "$GW_IMG" -c 'cd /tmp && python3 -m unittest discover -s /src/tests' >"$OUT/last.out" 2>"$OUT/last.err"; then
  pass "unit tests"
else
  fail "unit tests" "$OUT/last.err"
fi

echo "Running the integration cases ..."

# --- setup --gateway --------------------------------------------------------------

check "setup --gateway builds the image, labelled with its sources' hash" bash -c \
  "grep -q 'Building $GW_IMG from $GW_SRC' '$OUT/setup1.out' && [[ -n \"\$($ENGINE image inspect -f '{{index .Config.Labels \"agentcubicle.gateway-context\"}}' '$GW_IMG')\" ]]"
"$AC" setup --gateway >"$OUT/last.out" 2>"$OUT/last.err"
check "setup --gateway with unchanged sources does not rebuild" bash -c "grep -qx 'Image $GW_IMG is ready.' '$OUT/last.out' && ! grep -q Building '$OUT/last.out'"
cp -r "$GW_SRC" "$WORK/gwcopy"
touch "$WORK/gwcopy/tests/new-test-file"
"$AC" setup --gateway-dir "$WORK/gwcopy" >"$OUT/last.out" 2>"$OUT/last.err"
check "a change under tests/ does not rebuild" grep -qx "Image $GW_IMG is ready." "$OUT/last.out"
echo "# changed" >>"$WORK/gwcopy/Containerfile"
"$AC" setup --gateway-dir "$WORK/gwcopy" >"$OUT/last.out" 2>"$OUT/last.err"
check "setup --gateway-dir DIR rebuilds when the sources changed" bash -c "grep -q 'Rebuilding $GW_IMG from $WORK/gwcopy (its sources changed)' '$OUT/last.out' && grep -q '^Done' '$OUT/last.out'"
mkdir -p "$WORK/bin" "$WORK/alone"
ln -s "$AC" "$WORK/bin/agentcubicle"
"$WORK/bin/agentcubicle" setup --gateway >"$OUT/last.out" 2>"$OUT/last.err"
check "the script finds gateway/ through a symlink" grep -q "Rebuilding $GW_IMG from $GW_SRC" "$OUT/last.out"
cp "$AC" "$WORK/alone/agentcubicle"
"$WORK/alone/agentcubicle" setup --gateway >"$OUT/last.out" 2>"$OUT/last.err"
check "a script installed alone says where it looked, and about --gateway-dir" bash -c "grep -q 'looked for $WORK/alone/gateway/Containerfile' '$OUT/last.err' && grep -q -- --gateway-dir '$OUT/last.err' && ! grep -q 'is ready' '$OUT/last.out'"
"$AC" setup --gateway-dir "$WORK/nope" >"$OUT/last.out" 2>"$OUT/last.err"
check "--gateway-dir without a Containerfile is refused" has "$OUT/last.err" "--gateway-dir $WORK/nope has no Containerfile"
check "the agent image has ssh and the ssh_config.d include" "$ENGINE" run --rm --entrypoint sh "$MAIN_IMG" -c \
  'command -v ssh >/dev/null && grep -qx "Include /run/ac-ssh/ssh_config" /etc/ssh/ssh_config.d/agentcubicle.conf && ssh -G xcp1 >/dev/null 2>&1'
"$AC" check >"$OUT/last.out" 2>"$OUT/last.err"
check "check reports openssh-client" grep -q "✓ openssh-client" "$OUT/last.out"

# --- gateway start, stop, status --------------------------------------------------

"$AC" gateway status >"$OUT/last.out" 2>"$OUT/last.err"
check "gateway status when it is not running" bash -c "grep -q 'is not running; start it with: agentcubicle gateway start' '$OUT/last.out' && grep -q 'Image $GW_IMG: built [0-9][0-9]* day(s) ago, asyncssh 2' '$OUT/last.out'"
AGENTCUBICLE_TEST_GATEWAY_IMAGE="$P-missing" "$AC" gateway start >"$OUT/last.out" 2>"$OUT/last.err"
check "gateway start without the image says to run setup --gateway" has "$OUT/last.err" "run 'agentcubicle setup --gateway'"
$ENGINE run -d --rm --name "ac-$P-foreign" --label "acgwtest=$P" --label agentcubicle.owner-uid=4242424 "$AGENT_IMG" sleep 600 >/dev/null
AGENTCUBICLE_TEST_GATEWAY_NAME="ac-$P-foreign" "$AC" gateway start >"$OUT/last.out" 2>"$OUT/last.err"
check "a gateway container of another user is refused, not used" has "$OUT/last.err" "exists but does not belong to you (owner UID: 4242424)"
$ENGINE rm -f "ac-$P-foreign" >/dev/null 2>&1
AGENTCUBICLE_TEST_GATEWAY_DIR="$WORK/fresh" AGENTCUBICLE_TEST_GATEWAY_NAME="ac-$P-fresh" "$AC" gateway start >"$OUT/last.out" 2>"$OUT/last.err"
check "the first start creates the config: hosts with an example, keys/ mode 700, its host key" bash -c \
  "grep -q '^# xcp1   root@192.168.1.50' '$WORK/fresh/config/hosts' && [[ \$(stat -c %a '$WORK/fresh/config/keys') == 700 ]] && [[ -s '$WORK/fresh/state/gateway_host_key' ]] && [[ -d '$WORK/fresh/run/locks' ]]"
check "the gateway container is locked down and labelled with its owner" bash -c \
  "[[ \$($ENGINE inspect -f '{{.HostConfig.ReadonlyRootfs}} {{index .Config.Labels \"agentcubicle.owner-uid\"}}' ac-$P-fresh) == 'true $(id -u)' ]]"
if [[ "$(loginctl show-user "$(id -u)" -p Linger --value 2>/dev/null)" == no ]]; then
  check "gateway start warns when lingering is off" has "$OUT/last.err" "loginctl enable-linger"
else
  check "gateway start does not warn when lingering is on" hasnt "$OUT/last.err" "lingering is off"
fi
AGENTCUBICLE_TEST_GATEWAY_DIR="$WORK/fresh" AGENTCUBICLE_TEST_GATEWAY_NAME="ac-$P-fresh" "$AC" gateway stop >/dev/null 2>&1

# --- The gateway on its own ---------------------------------------------------

check "gateway start starts it, and it answers gatewayctl ping" start_gateway
check "gateway start says it is running" has "$OUT/last.out" "The SSH gateway is running ($GW)."
"$AC" gateway start >"$OUT/last.out" 2>"$OUT/last.err"
check "gateway start does nothing when it already runs" has "$OUT/last.out" "already running"
check "gateway.err says it is ready" has "$STATE/gateway.err" "gateway ready"
check "the gateway's host key is generated and kept in the state directory" test -s "$STATE/gateway_host_key"

gwctl grant ac-nolock xcp1
check "grant refuses without the run's lock" has "$OUT/ctl.err" "no run holds locks/"
hold_lock ac-unknown
gwctl grant ac-unknown nope
check "grant refuses an unknown host" has "$OUT/ctl.err" "unknown host nope"
gwctl grant ac-unknown broken
check "grant refuses a host whose line is invalid, with the line number" has "$OUT/ctl.err" "line 15 of hosts is invalid: missing hostkey=MODE"
check "a refused grant leaves no directory" test ! -e "$RUNDIR/agents/$(id_of ac-unknown)"
release_lock ac-unknown

A=ac-proj-aaaaaaaa
B=ac-proj-bbbbbbbb
grant "$A" xcp1 warnh offh pinh down silent evil loose nokey wrongkey vm1 vm2 adminb
check "grant succeeds" has "$OUT/ctl.out" "granted xcp1"
ADIR="$RUNDIR/agents/$(id_of "$A")"
check "grant creates one socket per host" test -S "$ADIR/xcp1.sock" -a -S "$ADIR/vm2.sock" -a -S "$ADIR/evil.sock"
check "sockets are only usable by the user (mode 600)" test "$(stat -c %a "$ADIR/xcp1.sock")" = 600
check "grant writes a record with the container name" has "$RUNDIR/grants/$(id_of "$A")" "\"container\": \"$A\""
check "the agent's known_hosts holds the gateway's key under each name" \
  has "$ADIR/known_hosts" "xcp1 $(cut -d' ' -f1-2 <<<"$($ENGINE exec "$GW" python3 -c 'import asyncssh; print(asyncssh.read_private_key("/state/gateway_host_key").export_public_key().decode())')")"
grant "$B" vm2
check "a second agent gets its own directory" test -S "$RUNDIR/agents/$(id_of "$B")/vm2.sock"
# As the agent runs: ssh refuses an included config file that belongs to
# neither root nor the user running it (under docker, the user is renumbered
# to the host UID first, as agentcubicle does).
if [[ "$ENGINE" == podman ]]; then
  "$ENGINE" run --rm --entrypoint sh -v "$ADIR:/run/ac-ssh:ro" --security-opt label=disable "$MAIN_IMG" \
    -c 'ssh -G xcp1' >"$OUT/last.out" 2>"$OUT/last.err"
else
  "$ENGINE" run --rm --entrypoint sh -v "$ADIR:/run/ac-ssh:ro" -e "HOST_UID=$(id -u)" "$MAIN_IMG" \
    -c 'usermod -u "$HOST_UID" user && su -s /bin/sh -c "ssh -G xcp1" user' >"$OUT/last.out" 2>"$OUT/last.err"
fi
check "in the agent image, ssh -G shows the gateway's ProxyCommand" grep -q '^proxycommand .*/run/ac-ssh/xcp1.sock' "$OUT/last.out"

# setup --gateway --clear must refuse while the gateway runs, before touching
# any image: a guard engine refuses image removals and builds, in case it does not.
mkdir -p "$WORK/guard"
cat >"$WORK/guard/$ENGINE" <<EOF
#!/bin/sh
case "\$1 \$2" in
  "image rm"*|"rmi "*|"build "*|"commit "*) echo "guard: refused \$*" >&2; exit 99 ;;
esac
exec "$(command -v "$ENGINE")" "\$@"
EOF
chmod +x "$WORK/guard/$ENGINE"
PATH="$WORK/guard:$PATH" "$AC" setup --gateway --clear >"$OUT/last.out" 2>"$OUT/last.err"
check "setup --gateway --clear refuses while the gateway runs" bash -c "grep -q \"the SSH gateway is running; run 'agentcubicle gateway stop' first\" '$OUT/last.err' && ! grep -q guard: '$OUT/last.err'"

# --- Relaying -------------------------------------------------------------------

agent "$A" 'ssh xcp1 "echo out; echo err >&2; exit 3"; echo "status=$?"'
check "exec: exit status relayed" has "$OUT/last.out" "status=3"
check "exec: stdout and stderr kept apart" bash -c "grep -qx out '$OUT/last.out' && grep -qx err '$OUT/last.err' && ! grep -q err '$OUT/last.out'"
check "accept-new learns the host key on first connection" grep -q '^xcp1 ssh-' "$STATE/known_hosts"
check "the audit log records the learned key" has "$STATE/gateway.log" '"event": "hostkey-learned"'
agent "$A" 'echo hello-stdin | ssh xcp1 cat'
check "stdin relayed" grep -qx hello-stdin "$OUT/last.out"
agent "$A" 'ssh -o SetEnv=ACGW_SECRET=s3cr3t xcp1 "echo v=\$ACGW_SECRET"'
check "environment variables (SetEnv) relayed" grep -qx v=s3cr3t "$OUT/last.out"
check "the audit log has env names, not values" bash -c "grep -q '\"env\": \\[\"ACGW_SECRET\"\\]' '$STATE/gateway.log' && ! grep -q s3cr3t '$STATE/gateway.log'"
agent "$B" "ssh $HOSTADDR hostname"
check "address alias works when only one granted host uses it" grep -qx tb "$OUT/last.out"
agent "$A" 'ssh vm1 hostname; ssh vm2 hostname'
check "two granted hosts on one address with different ports" bash -c "grep -qx ta '$OUT/last.out' && grep -qx tb '$OUT/last.out'"
check "a shared address gets no alias" grep -q '^Host vm1$' "$ADIR/ssh_config"
# A host whose address is another host's name: its entry comes first, and
# must not match that name, or `ssh xcp1` would reach the decoy.
D=ac-decoy-eeeeeeee
echo "decoy    root@xcp1   key=test hostkey=accept-new" >>"$CFG/hosts"
grant "$D" decoy xcp1
check "an address that is another host's name is not an alias" grep -q '^Host decoy$' "$RUNDIR/agents/$(id_of "$D")/ssh_config"
agent "$D" 'ssh xcp1 hostname'
check "ssh to that name reaches its own host" grep -qx ta "$OUT/last.out"
gwctl revoke "$D"
release_lock "$D"
write_base_hosts
agent "$A" 'head -c 100000 /dev/urandom > /tmp/f && scp -q /tmp/f xcp1:/tmp/f && scp -q xcp1:/tmp/f /tmp/g && cmp /tmp/f /tmp/g && echo scp-ok'
check "scp both ways" grep -qx scp-ok "$OUT/last.out"
agent "$A" 'printf "put /etc/hostname /tmp/h\nget /tmp/h /tmp/h2\n" | sftp -q -b - xcp1 >/dev/null && cmp /etc/hostname /tmp/h2 && echo sftp-ok'
check "sftp" grep -qx sftp-ok "$OUT/last.out"
agent "$A" 'mkdir -p /tmp/d && echo x > /tmp/d/a && rsync -a /tmp/d/ xcp1:/tmp/rs/ && ssh xcp1 cat /tmp/rs/a'
check "rsync over ssh" grep -qx x "$OUT/last.out"
agent "$A" "export TERM=xterm; script -qec 'stty cols 100 rows 30; ssh -tt xcp1 \"stty size; sleep 3; stty size; echo TERM=\\\$TERM\" </dev/tty & p=\$!; sleep 1.5; stty cols 120 rows 40; kill -WINCH \$p; wait \$p' /dev/null"
tr -d '\r' <"$OUT/last.out" >"$OUT/pty.out"
check "pty with its size, a resize while connected, and TERM" bash -c "grep -aq '30 100' '$OUT/pty.out' && grep -aq '40 120' '$OUT/pty.out' && grep -aq 'TERM=xterm' '$OUT/pty.out'"
agent "$A" 'TERM= ssh -tt xcp1 "tty" </dev/null'
check "a pty is still given with an empty TERM" grep -q /dev/pts "$OUT/last.out"
agent "$A" 'ssh xcp1 "kill -TERM \$\$"; echo "status=$?"'
check "exit signal relayed" bash -c "grep -qx status=255 '$OUT/last.out' && grep -q '\"signal\": \"TERM\"' '$STATE/gateway.log'"
agent "$A" 'eval "$(ssh-agent)" >/dev/null; ssh -A xcp1 "echo auth=\${SSH_AUTH_SOCK:-none}"'
check "agent forwarding refused" grep -qx auth=none "$OUT/last.out"

# --- Refusals ---------------------------------------------------------------------

agent "$A" 'ssh admin@xcp1 true; echo "status=$?"'
check "mismatched user refused with a banner" bash -c "grep -q 'xcp1 is reached as root, not admin.' '$OUT/last.err' && grep -qx status=255 '$OUT/last.out'"
agent "$A" 'ssh adminb whoami'
check "a host defined with another user is reached as that user" grep -qx admin "$OUT/last.out"
agent "$A" 'ssh -o ExitOnForwardFailure=yes -R 9999:localhost:22 xcp1 true'
check "-R refused (remote port forwarding failed)" has "$OUT/last.err" "remote port forwarding failed"
agent "$A" 'ssh -W localhost:22 xcp1 </dev/null'
check "-W refused as administratively prohibited" has "$OUT/last.err" "administratively prohibited"
agent "$A" 'ssh -N -L 127.0.0.1:7777:localhost:22 xcp1 2>/tmp/l.err & sleep 2; nc -w 2 127.0.0.1 7777 </dev/null; sleep 1; kill $!; cat /tmp/l.err >&2'
check "-L refused as administratively prohibited when used" has "$OUT/last.err" "administratively prohibited"
check "refused forwarding is in the audit log" has "$STATE/gateway.log" '"reason": "forwarding"'
agent "$A" 'ssh -p 2222 xcp1 true'
check "ssh -p with another port fails with a message" has "$OUT/last.err" "xcp1 is reached on port ${PORTS[ta]} through the SSH gateway; another port cannot be chosen"
agent "$B" 'ls /run/ac-ssh; ssh -o BatchMode=yes -o ConnectTimeout=3 xcp1 true; echo "status=$?"'
check "two agents with different grants do not see each other's hosts" bash -c "grep -qx vm2.sock '$OUT/last.out' && ! grep -q xcp1.sock '$OUT/last.out' && grep -qx status=255 '$OUT/last.out'"
agent "$A" 'ssh evil'
check "channels opened by the target are refused" bash -c "grep -c ': refused' '$OUT/last.out' | grep -qx 3 && ! grep -q OPENED '$OUT/last.out'"
check "host key updates from the target are ignored" test "$(grep -c '^evil ' "$STATE/known_hosts")" = 1
check "the gateway survives a misbehaving target" gw_ping
agent "$A" "ssh xcp1 \"true $(head -c 5000 /dev/zero | tr '\0' x)\""
check "a command line over 4 KB is cut in the audit log, with its full length" bash -c "grep '\"command_length\": 5005' '$STATE/gateway.log' | grep -q '\"command_truncated\": true'"
check "audit records are one JSON object per line" "$ENGINE" run --rm --label "acgwtest=$P" -v "$STATE:/s:ro" \
  --security-opt label=disable --entrypoint python3 "$GW_IMG" -c '
import json
for line in open("/s/gateway.log"):
    json.loads(line)'


# --- Errors before the session (banners) -------------------------------------------

agent "$A" 'ssh down true'
check "unreachable target reported as a banner" has "$OUT/last.err" "agentcubicle gateway: cannot reach down"
start=$SECONDS
agent "$A" 'ssh silent true'
check "a target that never answers is reported within the connect timeout" bash -c "grep -q 'did not answer within 10 s' '$OUT/last.err' && (( $SECONDS - $start < 25 ))"
agent "$A" 'ssh loose true'
check "a key readable by others is refused" has "$OUT/last.err" "readable by group or others"
agent "$A" 'ssh nokey true'
check "a missing key is reported" has "$OUT/last.err" "keys/missing used for nokey does not exist"
agent "$A" 'ssh wrongkey true'
check "a target refusing the gateway's key is reported" has "$OUT/last.err" "refused the gateway's key keys/other"
agent "$A" 'ssh pinh true'
check "pin with no pinned key refused" has "$OUT/last.err" "pinh uses hostkey=pin but its key is not in the gateway's pinned known_hosts"
echo "pinh $($ENGINE exec "$P-tb" cat /etc/ssh/ssh_host_ed25519_key.pub | cut -d' ' -f1-2)" >"$CFG/known_hosts"
agent "$A" 'ssh pinh hostname'
check "pin with the right key connects" grep -qx tb "$OUT/last.out"
# (All targets share the host keys built into their image: use another key.)
echo "pinh $(cut -d' ' -f1-2 "$WORK/other.pub")" >"$CFG/known_hosts"
agent "$A" 'ssh pinh true'
check "pin with another key refused" has "$OUT/last.err" "does not match the one pinned"
cp "$CFG/known_hosts" "$WORK/pinned.bak"
echo "pinh ssh-ed25519 AAAAC3NzaC1lZDI1" >"$CFG/known_hosts"
agent "$A" 'ssh pinh true'
check "an unreadable pinned key is refused with a banner" has "$OUT/last.err" "a key for pinh in the gateway's pinned known_hosts cannot be read"
check "the refusal of an unreadable key is in the audit log" bash -c "grep '\"event\": \"refused\"' '$STATE/gateway.log' | grep -q 'pinh in the gateway.s pinned known_hosts cannot be read'"
mv "$WORK/pinned.bak" "$CFG/known_hosts"
echo "vm2 ssh-ed25519 AAAAC3NzaC1lZDI1" >>"$STATE/known_hosts"
agent "$A" 'ssh vm2 true'
check "an unreadable learned key is refused, pointing at host forget" has "$OUT/last.err" "the key the gateway learned for vm2 cannot be read"
forget vm2
agent "$A" 'ssh vm2 hostname'
check "host forget clears an unreadable learned key" grep -qx tb "$OUT/last.out"

# --- Host key modes ---------------------------------------------------------------

agent "$A" 'ssh warnh true && ssh offh true && echo ok'
check "warn and off hosts connect" grep -qx ok "$OUT/last.out"
check "off stores nothing and logs that the key was not checked" bash -c "! grep -q '^offh ' '$STATE/known_hosts' && grep -q 'hostkey-not-checked' '$STATE/gateway.log'"
stop_target ta
start_target ta -e REGEN=1
stop_target tw
start_target tw -e REGEN=1
agent "$A" 'ssh xcp1 true; echo "status=$?"'
check "accept-new refuses a changed key" bash -c "grep -q 'host key of xcp1 changed; ask the user to run agentcubicle host forget xcp1 if the machine was reinstalled' '$OUT/last.err' && grep -qx status=255 '$OUT/last.out'"
"$AC" host forget xcp1 >"$OUT/last.out" 2>"$OUT/last.err"
check "host forget removes the learned key" bash -c "grep -q 'Forgot the host key of xcp1' '$OUT/last.out' && ! grep -q '^xcp1 ' '$STATE/known_hosts' && grep -q '^warnh ' '$STATE/known_hosts'"
forget vm1
agent "$A" 'ssh xcp1 hostname'
check "accept-new learns again once the key is forgotten" grep -qx ta "$OUT/last.out"
"$AC" host forget xcp9 >"$OUT/last.out" 2>"$OUT/last.err"
check "host forget of a host with no learned key says so" grep -qx "No learned host key for xcp9." "$OUT/last.out"
"$AC" host forget pinh >"$OUT/last.out" 2>"$OUT/last.err"
check "host forget of a pin host says to edit the pinned known_hosts" bash -c "grep -q 'pinh uses hostkey=pin' '$OUT/last.err' && grep -q 'edit that file instead' '$OUT/last.err'"
"$AC" host forget offh >"$OUT/last.out" 2>"$OUT/last.err"
check "host forget of an off host says nothing is stored" has "$OUT/last.out" "offh uses hostkey=off"
"$AC" host forget 'bad/name' >"$OUT/last.out" 2>"$OUT/last.err"
check "host forget refuses an invalid name" has "$OUT/last.err" "invalid host name"
"$AC" host remember x >"$OUT/last.out" 2>"$OUT/last.err"
check "host with another action prints its usage" has "$OUT/last.err" "Usage: agentcubicle host forget NAME"
old_warn_key="$(grep '^warnh ' "$STATE/known_hosts")"
agent "$A" 'ssh warnh hostname'
check "warn reports a changed key and goes on" bash -c "grep -q 'host key of warnh changed since the last connection; accepted because warnh uses hostkey=warn. This is expected if warnh was just reinstalled; otherwise, tell the user.' '$OUT/last.err' && grep -qx tw '$OUT/last.out'"
check "warn stores the new key" bash -c "grep -q '^warnh ' '$STATE/known_hosts' && [[ \"\$(grep '^warnh ' '$STATE/known_hosts')\" != '$old_warn_key' ]]"
check "warn records the change in the audit log" bash -c "grep '\"event\": \"hostkey-changed\"' '$STATE/gateway.log' | grep -q '\"action\": \"accepted\"'"
agent "$A" 'ssh warnh true'
check "warn says nothing once the new key is stored" hasnt "$OUT/last.err" "changed since"
agent "$A" 'ssh offh true; echo "status=$?"'
check "off connects to a changed key without a word" bash -c "grep -qx status=0 '$OUT/last.out' && ! grep -q 'agentcubicle gateway' '$OUT/last.err'"
sed -i 's/^warnh .*/warnh ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl/' "$STATE/known_hosts"
agent "$A" 'ssh -q warnh true'
check "a banner is hidden by ssh -q" hasnt "$OUT/last.err" "changed since"

# --- Errors after authentication, and hangs ------------------------------------------

start=$SECONDS
agent "$A" 'timeout 20 ssh -s xcp1 nosuchsubsystem </dev/null; echo "status=$?"'
check "a refused subsystem ends the session with a message, no hang" bash -c "grep -q 'xcp1 refused to start the subsystem nosuchsubsystem' '$OUT/last.err' && grep -qx status=255 '$OUT/last.out'"
CM='-o ControlMaster=auto -o ControlPath=/tmp/cm -o ControlPersist=yes'
cm_script() {  # an agent that opens a ControlMaster connection, then waits for /sync/$1
  echo "rm -f /sync/$1 /sync/ready; ssh $CM -fN $2 && ssh $CM $2 echo first && touch /sync/ready && while [ ! -e /sync/$1 ]; do sleep 0.2; done; \
    for i in \$(seq 60); do ssh $CM -O check $2 2>/dev/null || break; sleep 0.25; done; \
    timeout 20 ssh $CM $2 echo second; echo \"status=\$?\""
}
cm_case() {  # cm_case NAME HOST ACTION...: runs ACTION while the agent holds a master connection
  local name="$1" host="$2"
  shift 2
  rm -f "$SYNC/ready" "$SYNC/go"
  agent "$A" "$(cm_script go "$host")" &
  local apid=$!
  wait_until 30 test -e "$SYNC/ready"
  "$@"
  touch "$SYNC/go"
  wait "$apid"
  check "$name" bash -c "grep -qx first '$OUT/last.out' && ! grep -qx second '$OUT/last.out' && grep -q '^status=' '$OUT/last.out'"
}
cm_case "ControlMaster: the agent's connection closes when the target drops" xcp1 stop_target ta
start_target ta
forget xcp1
forget vm1
cm_case "ControlMaster: a removed host line closes the open connection" vm1 sed -i '/^vm1 /d' "$CFG/hosts"
agent "$A" 'ssh vm1 true'
check "a host removed from the config is reported as a banner" has "$OUT/last.err" "vm1 was removed from the gateway configuration"
check "the ssh_config of the agents follows the config" grep -q '^Host vm1$' "$ADIR/ssh_config"
sed -i 's/^vm2 .*/vm2 root@nowhere/' "$CFG/hosts"
agent "$A" 'ssh vm2 true'
check "a line made invalid after the grant is reported as a banner, with its line number" has "$OUT/last.err" "vm2 cannot be used: line"
write_base_hosts
cm_case "ControlMaster: revoke closes the open connection" xcp1 gwctl revoke "$A"
check "revoke removes the agent's directory and grant record" test ! -e "$ADIR" -a ! -e "$RUNDIR/grants/$(id_of "$A")"
check "revoke is in the audit log" has "$STATE/gateway.log" '"event": "revoke"'

# --- Backpressure -------------------------------------------------------------------

grant "$A" xcp1
before=$(gw_rss_kb)
agent "$A" 'ssh xcp1 "head -c 300000000 /dev/zero" | { sleep 8; wc -c; }' &
apid=$!
sleep 5
during=$(gw_rss_kb)
wait "$apid"
check "download to a slow reader: complete, and the gateway does not buffer it (RSS ${before} -> ${during} kB)" \
  bash -c "grep -qx 300000000 '$OUT/last.out' && (( $during - $before < 60000 ))"
agent "$A" 'head -c 300000000 /dev/zero | ssh xcp1 "sleep 8; wc -c"' &
apid=$!
sleep 5
during=$(gw_rss_kb)
wait "$apid"
check "upload to a slow reader: complete, and the gateway does not buffer it (RSS ${before} -> ${during} kB)" \
  bash -c "grep -qx 300000000 '$OUT/last.out' && (( $during - $before < 60000 ))"

# --- gatewayctl, gateway status, pickers, cleanup ------------------------------------

"$AC" gateway status >"$OUT/last.out" 2>"$OUT/last.err"
check "gateway status lists the agents with their hosts, the image's age and asyncssh" bash -c \
  "grep -q '^$A: xcp1' '$OUT/last.out' && grep -q 'is running ($GW)' '$OUT/last.out' && grep -q 'built [0-9][0-9]* day(s) ago, asyncssh 2' '$OUT/last.out'"
"$AC" shell </dev/null >"$OUT/last.out" 2>"$OUT/last.err"
check "the shell picker leaves the gateway out" bash -c "! grep -q ') $GW\$' '$OUT/last.out' && { ! grep -q 'No running containers' '$OUT/last.out' || grep -q \"agentcubicle shell --name $GW' opens a shell in it\" '$OUT/last.out'; }"
script -qec "$AC shell --name $GW" /dev/null <<<'echo inside-$((6*7)); exit' >"$OUT/last.out" 2>&1
check "shell --name reaches the gateway" grep -q inside-42 "$OUT/last.out"
PATH="$WORK/guard:$PATH" "$AC" commit </dev/null >"$OUT/last.out" 2>"$OUT/last.err"
check "the commit picker leaves the gateway out" bash -c "! grep -q ') $GW\$' '$OUT/last.out' && ! grep -q guard: '$OUT/last.err'"
PATH="$WORK/guard:$PATH" "$AC" commit --name "$GW" >"$OUT/last.out" 2>"$OUT/last.err"
check "commit --name refuses the gateway" bash -c "grep -q '$GW is the SSH gateway, not an agent' '$OUT/last.err' && ! grep -q guard: '$OUT/last.err'"

gwctl status
check "status lists the agents and their hosts" bash -c "grep -q '^$A: xcp1' '$OUT/ctl.out' && grep -q '^$B: vm2' '$OUT/ctl.out' && grep -q '^asyncssh ' '$OUT/ctl.out'"
check "status reports invalid lines of hosts" has "$OUT/ctl.out" "hosts, line 15 (broken): missing hostkey=MODE"
grant "$A" vm1
check "a grant is replaced, not added to" test -S "$ADIR/vm1.sock" -a ! -e "$ADIR/xcp1.sock"
gwctl revoke "$A"
release_lock "$A"
K=ac-keep-cccccccc
hold_lock "$K"
gwctl grant --keep-dir "$K" xcp1
gwctl revoke "$K"
KDIR="$RUNDIR/agents/$(id_of "$K")"
check "revoke of a --keep-container grant empties its directory and keeps it" bash -c "[[ -d '$KDIR' && -z \"\$(ls -A '$KDIR')\" ]]"
release_lock "$K"
S=ac-swept-dddddddd
grant "$S" xcp1
release_lock "$S"
gwctl sweep
# (The gateway's own periodic sweep may get there first: either one counts.)
check "sweep revokes a grant whose lock is free" bash -c \
  "grep -q '\"event\": \"revoke\", \"container\": \"$S\", \"reason\": \"sweep\"' '$STATE/gateway.log' && [[ ! -e '$RUNDIR/agents/$(id_of "$S")' && ! -e '$RUNDIR/grants/$(id_of "$S")' ]]"
grant "$S" xcp1
release_lock "$S"
check "a grant whose lock is freed is swept within 5 s without any command" wait_until 10 test ! -e "$RUNDIR/grants/$(id_of "$S")"
check "lock files are never unlinked" test -e "$RUNDIR/locks/$(id_of "$S").lock"

# --- Stop and restart ---------------------------------------------------------------

# --- Runs with --host ------------------------------------------------------------------

R1="ac-$P-run1"
acrun 'ssh xcp1 hostname > /home/user/project/o1.txt; env > /home/user/project/env.txt' --name "$R1" --host xcp1
check "a run with --host reaches the host with plain ssh" grep -qx ta "$PROJ/o1.txt"
check "the agent is not told which hosts it has" bash -c "[[ -s '$PROJ/env.txt' ]] && ! grep -q xcp1 '$PROJ/env.txt'"
check "the grant is revoked, and its directory removed, when the run ends" bash -c \
  "grep -q '\"event\": \"grant\", \"container\": \"$R1\"' '$STATE/gateway.log' && [[ ! -e '$RUNDIR/grants/$(id_of "$R1")' && ! -e '$RUNDIR/agents/$(id_of "$R1")' ]] && grep -q '\"event\": \"revoke\", \"container\": \"$R1\"' '$STATE/gateway.log'"
acrun 'ssh xcp1 hostname > /home/user/project/o2.txt; ssh vm2 hostname >> /home/user/project/o2.txt' --host xcp1 --host vm2
check "--host is repeatable" bash -c "[[ \$(cat '$PROJ/o2.txt' | tr '\n' ' ') == 'ta tb ' ]]"
acrun 'exit 7' --host xcp1
check "the run's exit status is kept" test $? = 7
rm -f "$PROJ/ran"
acrun 'touch /home/user/project/ran' --name "ac-$P-unknown" --host nope
check "an unknown host stops the run before it starts" bash -c \
  "grep -q 'unknown host nope' '$OUT/last.err' && [[ ! -e '$PROJ/ran' ]] && [[ -z \$($ENGINE ps -aq --filter name=^ac-$P-unknown\$) ]]"
acrun 'true' --host 'bad/name'
check "an invalid --host value is refused" has "$OUT/last.err" "--host needs a host NAME"
# (Built images do not keep their base as a local image with docker's BuildKit.)
$ENGINE pull -q docker.io/library/alpine:3.22 >/dev/null 2>&1
acrun 'touch /home/user/project/ran' --host xcp1 --img docker.io/library/alpine:3.22
check "--host on an image without ssh stops with a hint" bash -c \
  "grep -q 'ssh in this container does not go through the SSH gateway' '$OUT/last.err' && [[ ! -e '$PROJ/ran' ]]"
if [[ -d /etc/ssh ]]; then
  acrun 'touch /home/user/project/ran' --host xcp1 --mount /etc/ssh:/etc/ssh:ro
  check "--host with --mount /etc/ssh:/etc/ssh:ro stops with a hint" bash -c \
    "grep -q 'or a --mount over /etc/ssh' '$OUT/last.err' && [[ ! -e '$PROJ/ran' ]]"
fi
BUSY="ac-$P-busy"
hold_lock "$BUSY"
start=$SECONDS
acrun 'true' --name "$BUSY" --host xcp1
check "a run whose lock stays held past 10 s is refused" bash -c \
  "grep -q 'another run named $BUSY is still using the gateway' '$OUT/last.err' && (( $SECONDS - $start >= 9 ))"
release_lock "$BUSY"
KEPT="ac-$P-keep2"
acrun 'ssh xcp1 true' --name "$KEPT" --host xcp1 --keep-container
check "a --keep-container run's grant is revoked, its directory emptied and kept" bash -c \
  "grep -q '\"keep_dir\": true' '$STATE/gateway.log' && [[ ! -e '$RUNDIR/grants/$(id_of "$KEPT")' && -d '$RUNDIR/agents/$(id_of "$KEPT")' && -z \$(ls -A '$RUNDIR/agents/$(id_of "$KEPT")') ]]"
"$ENGINE" start "$KEPT" >"$OUT/last.out" 2>"$OUT/last.err"
check "the kept container can be started again (its mount source is there)" test $? = 0
$ENGINE rm -f "$KEPT" >/dev/null 2>&1

KILLED="ac-$P-killed"
acrun_bg "$OUT/killed.out" 'sleep 6' --name "$KILLED" --host xcp1
kpid=$!
wait_until 30 has_grant "$KILLED"
wait_until 30 ctr_running "$KILLED"
kill -KILL "$kpid" 2>/dev/null
wait "$kpid" 2>/dev/null
sleep 1
check "after SIGKILL of the run, the engine client keeps the grant while it runs" has_grant "$KILLED"
wait_until 25 no_grant "$KILLED"
check "once the client is gone, the sweep revokes the grant" bash -c \
  "grep -q '\"event\": \"grant\", \"container\": \"$KILLED\"' '$STATE/gateway.log' && [[ ! -e '$RUNDIR/grants/$(id_of "$KILLED")' ]]"

SAME="ac-$P-same"
acrun_bg "$OUT/same1.out" 'sleep 60' --name "$SAME" --host xcp1
s1pid=$!
wait_until 30 has_grant "$SAME"
wait_until 30 ctr_running "$SAME"
acrun 'ssh vm2 hostname > /home/user/project/same.txt; ls /run/ac-ssh > /home/user/project/same-ls.txt' --name "$SAME" --host vm2
wait "$s1pid" 2>/dev/null
check "reusing a running run's --name replaces it, then gets its own grant" bash -c \
  "grep -qx tb '$PROJ/same.txt' && grep -qx vm2.sock '$PROJ/same-ls.txt' && ! grep -q xcp1 '$PROJ/same-ls.txt'"
check "and the second run's grant is gone once it ends" bash -c "[[ -s '$PROJ/same.txt' && ! -e '$RUNDIR/grants/$(id_of "$SAME")' ]]"

# cleanup removes every exited ac- container of the user: only run it when
# there is none but this run's.
OTHERS="$($ENGINE ps -a --filter 'name=^ac-' --filter status=exited --format '{{.Names}}' | grep -v "^ac-$P-" || true)"
if [[ -n "$OTHERS" ]]; then
  echo "SKIP  cleanup (it would also remove other exited ac- containers: $(echo "$OTHERS" | tr '\n' ' '))"
else
  KC="ac-$P-kept"
  $ENGINE run --name "$KC" --label "acgwtest=$P" "$AGENT_IMG" true >/dev/null 2>&1
  hold_lock "$KC"
  gwctl grant --keep-dir "$KC" xcp1
  gwctl revoke "$KC"
  release_lock "$KC"
  "$AC" cleanup >"$OUT/last.out" 2>"$OUT/last.err"
  check "cleanup removes a kept container and its kept socket directory" bash -c \
    "[[ -z \$($ENGINE ps -aq --filter name=^$KC\$) && ! -e '$RUNDIR/agents/$(id_of "$KC")' ]]"
fi

grant "$A" xcp1
"$AC" gateway restart >"$OUT/last.out" 2>"$OUT/last.err"
agent "$A" 'ssh xcp1 hostname'
check "gateway restart keeps the grants of running agents" grep -qx ta "$OUT/last.out"
rm -f "$PROJ/go" "$PROJ/r1.txt" "$PROJ/r2.txt" "$PROJ/r2.err"
acrun_bg "$OUT/restart.out" 'ssh xcp1 hostname > /home/user/project/r1.txt; while [ ! -e /home/user/project/go ]; do sleep 0.2; done; ssh xcp1 hostname > /home/user/project/r2.txt' --host xcp1
rpid=$!
wait_until 60 test -s "$PROJ/r1.txt"
"$AC" gateway restart >"$OUT/last.out" 2>"$OUT/last.err"
touch "$PROJ/go"
wait "$rpid"
check "gateway restart with a real run going: it reconnects afterwards" grep -qx ta "$PROJ/r2.txt"
rm -f "$PROJ/go"
acrun_bg "$OUT/stopped.out" 'touch /home/user/project/ready; while [ ! -e /home/user/project/go ]; do sleep 0.2; done; ssh xcp1 true 2> /home/user/project/stopped.err' --host xcp1
rpid=$!
wait_until 60 test -e "$PROJ/ready"
stop_gateway
touch "$PROJ/go"
wait "$rpid"
check "gateway stop with a real run going: the agent is told it is not reachable" has "$PROJ/stopped.err" "agentcubicle: the SSH gateway is not reachable"
check "a run that ends while the gateway is stopped only warns" has "$OUT/stopped.out" "could not revoke the SSH gateway's grant"
acrun 'true' --host xcp1
check "--host with the gateway stopped says to start it" has "$OUT/last.err" "start it with: agentcubicle gateway start"
start_gateway
R=ac-gone-eeeeeeee
grant "$R" xcp1
stop_gateway
check "gateway stop says grants are kept" has "$OUT/last.out" "Grants are kept"
check "SIGTERM stops the gateway cleanly" bash -c "grep -q 'gateway stopped' '$STATE/gateway.err' && tail -n1 '$STATE/gateway.log' | grep -q gateway-stop"
check "stop unlinks the sockets and keeps the grant records" test ! -e "$ADIR/xcp1.sock" -a -e "$RUNDIR/grants/$(id_of "$A")"
agent "$A" 'ssh xcp1 true'
check "with the gateway stopped, the agent is told it is not reachable" has "$OUT/last.err" "agentcubicle: the SSH gateway is not reachable; ask the user to run agentcubicle gateway status"
release_lock "$R"
start_gateway
agent "$A" 'ssh xcp1 hostname'
check "after a restart, sockets are recreated and the grant works" grep -qx ta "$OUT/last.out"
check "at start, a grant whose run ended meanwhile is swept" test ! -e "$RUNDIR/grants/$(id_of "$R")"

# --- Summary --------------------------------------------------------------------------

echo
echo "$PASSED passed, $FAILED failed"
if ((FAILED > 0)); then
  printf '  failed: %s\n' "${FAILED_NAMES[@]}"
  echo "--- end of gateway.err"
  tail -n 30 "$STATE/gateway.err" 2>/dev/null
  exit 1
fi
