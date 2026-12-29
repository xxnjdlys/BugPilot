#!/bin/sh
# Independent Linux feasibility test. Never accepts project input or installs services.
set -eu
PATH=/usr/bin:/bin
unset CDPATH ENV BASH_ENV TMPDIR
umask 077
[ "$(uname -s)" = Linux ] || { echo platform=unsupported; exit 2; }
uid=$(id -u)
[ "$uid" -gt 0 ] || { echo account=unsupported; exit 2; }

manager() {
    tool=$1
    shift
    env -i PATH="$PATH" XDG_RUNTIME_DIR="/run/user/$uid" "$tool" --user "$@"
}

root=$(mktemp -d /tmp/bugpilot-linux-XXXXXXXXXXXX)
unit=${root##*/}.service
control() {
    target=$(manager systemctl show "$unit" --property=WorkingDirectory --value) || return 1
    [ "$target" = "$root" ] || return 1
    manager systemctl "$1" "$unit"
}

cleanup() {
    status=$?
    if [ -e "$root/starting" ]; then
        control stop >/dev/null 2>&1 || status=1
    fi
    rm -rf "$root" || status=1
    exit "$status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

repo_git() {
    env -i PATH="$PATH" HOME="$root" GIT_CONFIG_NOSYSTEM=1 git \
        -c user.name=Probe -c user.email=probe@example.invalid \
        -c core.hooksPath=/dev/null "$@"
}

worktree() {
    repo_git init -q --template= repo
    echo base > repo/file
    repo_git -C repo add file
    repo_git -C repo commit -qm base
    repo_git -C repo worktree add -qb probe ../branch
    echo fixed > branch/file
    repo_git -C branch commit -qam fixed
    branch_value=$(repo_git -C branch show HEAD:file)
    base_value=$(repo_git -C repo show HEAD:file)
    [ "$branch_value" = fixed ]
    [ "$base_value" = base ]
    [ "$(cat repo/file)" = base ]
    repo_git -C repo worktree remove ../branch
}

service() {
    echo retained > data
    echo v1 > v1
    echo v2 > v2
    chmod 400 v1 v2
    cat > daemon <<'EOF'
set -eu
read -r version < current
read -r value < data
echo "$version $$ $value" > seen
/usr/bin/systemd-notify --ready
exec /bin/sleep 30
EOF
    previous=
    for version in v1 v2 v1; do
        ln -sfn "$version" current
        if [ -z "$previous" ]; then
            touch starting
            manager systemd-run --quiet --collect --unit="$unit" --working-directory="$root" \
                --service-type=notify -p NotifyAccess=all -p NoNewPrivileges=yes \
                -p RuntimeMaxSec=30 -p TimeoutStartSec=5 -p TimeoutStopSec=3 /bin/sh daemon
        else
            control restart
        fi
        pid=$(manager systemctl show "$unit" --property=MainPID --value)
        [ "$pid" -gt 1 ]
        [ "$pid" != "$previous" ]
        [ "$(cat seen)" = "$version $pid retained" ]
        previous=$pid
    done
    control stop
    rm starting
}

sandbox() {
    mkdir baseline writable
    echo hidden > private
    echo base > baseline/file
    net=$(readlink /proc/self/ns/net)
    [ -n "$net" ]
    env -i PATH="$PATH" bwrap --die-with-parent --new-session --unshare-all \
        --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --ro-bind-try /lib64 /lib64 \
        --proc /proc --dev /dev --ro-bind "$root/baseline" /base --bind "$root/writable" /work \
        /bin/sh -eu -c '
            [ ! -e "$1" ]
            [ "$(cat /base/file)" = base ]
            if (echo override > /base/file) 2>/dev/null; then exit 1; fi
            current=$(readlink /proc/self/ns/net)
            [ -n "$current" ]
            [ "$current" != "$2" ]
            [ "$(grep -c ":" /proc/net/dev)" = 1 ]
            grep -q "lo:" /proc/net/dev
            echo isolated > /work/result
        ' sh "$root/private" "$net"
    [ "$(cat writable/result)" = isolated ]
    [ "$(cat baseline/file)" = base ]
}

# Run each check in its own errexit shell; keep reporting after a negative result.
check() {
    (set -e; cd "$root"; "$1") 2>/dev/null
    if [ "$?" = 0 ]; then
        echo "$1=ok"
    else
        echo "$1=blocked"
        failed=1
    fi
}

set +e
failed=0
check worktree
check service
if command -v bwrap >/dev/null; then
    check sandbox
else
    echo sandbox=missing-bwrap
    failed=1
fi
exit "$failed"
