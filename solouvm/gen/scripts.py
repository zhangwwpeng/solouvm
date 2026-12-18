"""Bash execution wrappers generated for B: ``run_job.sh`` and ``launch.sh``."""

from __future__ import annotations

from solouvm._version import __version__
from solouvm.backends.vcs import (
    LINK_VALUE_FLAGS,
    VCS_SHARED_VALUE_FLAGS,
    VLOGAN_OPTIONS,
    VLOGAN_SOURCE_SUFFIXES,
    VLOGAN_VALUE_FLAGS,
)
from solouvm.gen.shell import check_no_newlines

__all__ = ["LAUNCH_SH", "RUN_JOB_SH", "render_launch", "render_run_job"]

BUILD_OUTPUT_READY_SH = r"""
build_output_ready() {
    case "$2" in
        none) return 0 ;;
        executable) [ -f "$1/$3" ] && [ -x "$1/$3" ] && [ -s "$1/$3" ] ;;
        file) [ -f "$1/$3" ] && [ -s "$1/$3" ] ;;
        directory) [ -d "$1/$3" ] && [ -r "$1/$3" ] &&
            (shopt -s nullglob dotglob; entries=("$1/$3/"*); [ "${#entries[@]}" -gt 0 ]) ;;
        *) return 1 ;;
    esac
}
"""

VCS_ENV_SH = r"""
vcs_environment() {
    local name
    local environment=()
    local site_variables=()
    read -r -a site_variables <<< "${SOLOUVM_VCS_ENV:-}"
    for name in PATH HOME USER LOGNAME SHELL TMPDIR TMP TEMP \
        LD_LIBRARY_PATH LD_PRELOAD LIBRARY_PATH CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH \
        CC CXX CFLAGS CXXFLAGS LDFLAGS \
        VCS_HOME VCS_ARCH_OVERRIDE VCS_TARGET_ARCH VCS_ARCH VCS_CC VCS_CXX VCS_LD \
        VCS_MODE VCS_PLATFORM VCS_UVM_HOME UVM_HOME VIP_HOME VERDI_HOME NOVAS_HOME \
        SYNOPSYS SYNOPSYS_HOME SYNOPSYS_SIM_SETUP SNPSLMD_LICENSE_FILE LM_LICENSE_FILE \
        SNPSLMD_QUEUE CDS_LIC_FILE SOLOUVM_ROOT SOLOUVM_OUTDIR \
        ${site_variables[@]+"${site_variables[@]}"}; do
        [[ $name =~ ^[a-zA-Z_][a-zA-Z0-9_]*$ ]] || continue
        if [ "${!name+x}" = x ]; then environment+=("$name=${!name}"); fi
    done
    env -i LC_ALL=C TZ=UTC "${environment[@]}" "$@"
}
"""

BUILD_LOCK_SH = r"""
lock_host() {
    hostname
}

file_second() {
    stat -c %Y -- "$1" 2>/dev/null || stat -f %m "$1"
}

lock_boot() {
    local boot
    if [ -r /proc/sys/kernel/random/boot_id ] &&
        read -r boot < /proc/sys/kernel/random/boot_id; then
        printf '%s\n' "$boot"
    else
        boot=$(LC_ALL=C TZ=UTC /usr/sbin/sysctl -n kern.boottime 2>/dev/null) || return 1
        printf '%s\n' "${boot%%\}*}" | tr -d '[:space:]'
    fi
}

lock_start_time() {
    local pid=$1 stat
    local fields=()
    if [ -d /proc/self ]; then
        read -r stat 2>/dev/null < "/proc/$pid/stat" || return 1
        read -r -a fields <<< "${stat##*) }"
        [ "${fields[0]-}" != Z ] && [ -n "${fields[19]-}" ] || return 1
        printf '%s\n' "${fields[19]}"
    else
        stat=$(LC_ALL=C TZ=UTC command -p ps -p "$pid" -o state= -o lstart=) || return 1
        read -r -a fields <<< "$stat"
        [[ ${fields[0]-} != Z* ]] && [ "${#fields[@]}" -gt 1 ] || return 1
        printf '%s\n' "${fields[*]:1}" | tr ' ' '-'
    fi
}

write_lock_owner() {
    local record=$1 pid=$2 boot start
    boot=$(lock_boot) && [ -n "$boot" ] || return 1
    start=$(lock_start_time "$pid") || return 1
    printf 'v2 %s %s %s %s\n' "$(lock_host)" "$boot" "$pid" "$start" > "$record"
}

lock_owner_dead() {
    local record=$1 allow_foreign=${2:-0}
    local version owner_host boot pid start expires current heartbeat now
    if [ ! -f "$record" ]; then return 1; fi
    read -r version owner_host boot pid start 2>/dev/null < "$record" || return 1
    current=$(lock_host) && [ -n "$current" ] || return 1
    if [ "$version" = v2 ]; then
        [ -n "$owner_host" ] && [[ $pid =~ ^[1-9][0-9]*$ ]] &&
            [ -n "$boot" ] && [ -n "$start" ] || return 1
        if [ "$owner_host" != "$current" ]; then
            [ "$allow_foreign" -eq 1 ] || return 1
            heartbeat=$(file_second "$record") && now=$(date +%s) || return 1
            [ "$((now - heartbeat))" -gt 60 ]
            return
        fi
        current=$(lock_boot)
        [ -n "$current" ] || return 1
        [ "$boot" = "$current" ] || return 0
        if current=$(lock_start_time "$pid"); then
            [ "$start" != "$current" ]
        else
            current=$(LC_ALL=C command -p ps -p "$pid" -o stat= 2>/dev/null) || current=
            read -r current _ <<< "$current"
            [[ $current == Z* ]] || { [ -z "$current" ] && ! kill -0 "$pid" 2>/dev/null; }
        fi
    else
        expires=$boot
        pid=$owner_host
        if [ "${version%%.*}" = "${current%%.*}" ] && [[ $pid =~ ^[1-9][0-9]*$ ]]; then
            ! kill -0 "$pid" 2>/dev/null
        elif [ "$allow_foreign" -eq 1 ] &&
            [[ $record == */.users/* && $expires =~ ^[1-9][0-9]*$ ]]; then
            [ "$(date +%s)" -ge "$expires" ]
        else
            return 1
        fi
    fi
}

start_lock_heartbeat() {
    local record=$1
    (
        while sleep 5 && [ -f "$record" ] && ! lock_owner_dead "$record"; do
            touch -c "$record" || exit
        done
    ) </dev/null >/dev/null 2>&1 &
    lock_heartbeat_pid=$!
}

acquire_build_lock() {
    local directory=$1 record=$2
    if ! mkdir "$directory" 2>/dev/null; then return 1; fi
    if ! write_lock_owner "$record" "$$"; then
        rm -f "$record"
        command -p rmdir "$directory"
        return 2
    fi
    start_lock_heartbeat "$record"
}

release_build_lock() {
    local directory=$1 record=$2 heartbeat=$3
    kill "$heartbeat" 2>/dev/null || true
    if rm "$record" 2>/dev/null; then command -p rmdir "$directory" 2>/dev/null || true; fi
}

reap_stale_lock() {
    local directory=$1 allow_foreign=${2:-0} record found=0
    [ -d "$directory" ] && [ ! -L "$directory" ] || return 1
    for record in "$directory"/owner.* "$directory"/owner; do
        [ -f "$record" ] || continue
        lock_owner_dead "$record" "$allow_foreign" || return 1
        found=1
    done
    if [ "${3:-}" = preview ]; then
        [ -z "$(command -p find "$directory" -mindepth 1 -maxdepth 1 \
            ! \( -type f \( -name owner -o -name 'owner.*' \) \) -print)" ] || return 1
        [ "$found" -eq 1 ] || [ -n "$(command -p find "$directory" -prune -mmin +1 -print)" ]
        return
    fi
    for record in "$directory"/owner.* "$directory"/owner; do
        [ -f "$record" ] || continue
        lock_owner_dead "$record" "$allow_foreign" && rm "$record" 2>/dev/null || return 1
    done
    if [ "$found" -eq 1 ] ||
        [ -n "$(command -p find "$directory" -prune -mmin +1 -print)" ]; then
        command -p rmdir "$directory" 2>/dev/null
    else
        return 1
    fi
}
"""

XEZIM_CACHE_SH = r"""
xezim_cache_max_entries=32

xezim_cache_lock() {
    local limit=${timeout_s:-60}
    local deadline=$((SECONDS + ${limit%%.*} + 1))
    until acquire_build_lock "$cache_guard" "$cache_owner"; do
        [ "$?" -eq 1 ] && [ ! -L "$cache_guard" ] || return 1
        if reap_stale_lock "$cache_guard"; then continue; fi
        [ "$SECONDS" -lt "$deadline" ] && [ -d "${cache_guard%/*}" ] || return 1
        sleep 0.1
    done
    cache_heartbeat=$lock_heartbeat_pid
}

xezim_cache_unlock() {
    if [ -n "$cache_heartbeat" ]; then
        release_build_lock "$cache_guard" "$cache_owner" "$cache_heartbeat"
        cache_heartbeat=
    fi
}

xezim_manifest() (
    set -o pipefail
    cd -- "$1" || exit 1
    local index=${2:-} entry unexpected
    unexpected=$(find . ! -type d ! -type f -print) && [ -z "$unexpected" ] || exit 1
    local hash=(sha256sum)
    if ! command -v sha256sum >/dev/null 2>&1; then hash=(shasum -a 256); fi
    if [ -z "$index" ]; then
        find . -type f -exec "${hash[@]}" {} + | LC_ALL=C sort
        exit
    fi
    shopt -s nullglob dotglob
    for entry in ./*; do
        find "$entry" -type f -exec "${hash[@]}" {} + |
            LC_ALL=C sort > "$index/${entry#./}" || exit 1
        cat -- "$index/${entry#./}" || exit 1
    done | LC_ALL=C sort
)

prepare_xezim_cache() {
    mkdir "$cache_private" "$tmp_dir/cache.seed" && xezim_cache_lock || return 1
    if [ ! -e "$cache_shared/.dirty" ] && [ ! -L "$cache_shared" ] &&
        [ ! -L "$cache_shared/data" ] && [ -s "$cache_shared/.ok" ] &&
        xezim_manifest "$cache_shared/data" "$tmp_dir/cache.seed" > "$tmp_dir/cache.manifest" &&
        cmp -s "$tmp_dir/cache.manifest" "$cache_shared/.ok"; then
        cp -R "$cache_shared/data/." "$cache_private/" &&
            chmod -R u+w "$cache_private" || return 1
    elif [ -e "$cache_shared" ] || [ -L "$cache_shared" ]; then
        printf '[xezim-cache] invalid or dirty snapshot; rebuilding\n'
        rm -rf -- "$cache_shared" "$tmp_dir/cache.seed" &&
            mkdir "$tmp_dir/cache.seed" || return 1
    fi
    xezim_cache_unlock
}

prune_xezim_cache() (
    set -o pipefail
    local directory=$1 index stamp updated entry
    shopt -s nullglob dotglob
    local entries=("$directory/"*)
    [ "${#entries[@]}" -gt "$xezim_cache_max_entries" ] || exit 0
    for index in "${!entries[@]}"; do
        stamp=$(file_second "${entries[index]}") || exit 1
        entry=${entries[index]##*/}
        updated=0
        if [ -s "$tmp_dir/cache.current/$entry" ] &&
            ! cmp -s "$tmp_dir/cache.current/$entry" "$tmp_dir/cache.seed/$entry"; then
            updated=1
        fi
        printf '%s %s %s\n' "$stamp" "$updated" "$index"
    done | LC_ALL=C sort -k1,1nr -k2,2nr -k3,3n |
        tail -n "+$((xezim_cache_max_entries + 1))" |
        while read -r stamp updated index; do
            rm -rf -- "${entries[index]}" || exit 1
        done
)

merge_xezim_cache() (
    shopt -s nullglob dotglob
    local data="$cache_shared/data" index entry
    local changed=() current=("$tmp_dir/cache.current/"*)
    for index in ${current[@]+"${current[@]}"}; do
        [ -s "$index" ] || continue
        entry=${index##*/}
        if ! cmp -s "$index" "$tmp_dir/cache.seed/$entry"; then
            changed+=("$entry")
        fi
    done
    local shared=("$data/"*)
    [ "${#changed[@]}" -gt 0 ] ||
        [ "${#shared[@]}" -gt "$xezim_cache_max_entries" ] || exit 0
    if [ -e "$cache_shared/.dirty" ] || [ -L "$cache_shared" ] || [ -L "$data" ]; then
        rm -rf -- "$cache_shared" || exit 1
        changed=()
        for index in ${current[@]+"${current[@]}"}; do
            if [ -s "$index" ]; then changed+=("${index##*/}"); fi
        done
    fi
    mkdir -p "$data" && touch "$cache_shared/.dirty" || exit 1
    for entry in ${changed[@]+"${changed[@]}"}; do
        rm -rf -- "$data/$entry" &&
            cp -R "$cache_private/$entry" "$data/$entry" &&
            touch "$data/$entry" &&
            find "$data/$entry" -type f -exec chmod a-w {} + || exit 1
    done
    prune_xezim_cache "$data" &&
        xezim_manifest "$data" > "$cache_shared/.ok.next" &&
        chmod a-w "$cache_shared/.ok.next" &&
        mv -f "$cache_shared/.ok.next" "$cache_shared/.ok" &&
        rm "$cache_shared/.dirty"
)

publish_xezim_cache() {
    mkdir "$tmp_dir/cache.current" &&
        xezim_manifest "$cache_private" "$tmp_dir/cache.current" > /dev/null || return 1
    xezim_cache_lock || return 1
    merge_xezim_cache || return 1
    xezim_cache_unlock
}
"""

RUN_JOB_SH = (
    r"""#!/usr/bin/env bash
# generated by solouvm __SOLOUVM_VERSION__ -- do not edit
set -u

GENERATOR_VERSION="__SOLOUVM_VERSION__"

kind=""
dir=""
log=""
run_id=""
job_id=""
try_n="1"
timeout_s=""
hang_s=""
lock=0
b_root=""
external_pkgs=()
setup_cmd=""
pre_cmd=""
post_cmd=""
mem_limit=""
env_items=()
vcs_env=0
questa_session=""
xezim_cache=""
output_kind=none
build_output=""

"""
    + BUILD_OUTPUT_READY_SH
    + VCS_ENV_SH
    + BUILD_LOCK_SH
    + XEZIM_CACHE_SH
    + r"""
while [ $# -gt 0 ]; do
    case "$1" in
        --kind)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            kind="$2"; shift 2 ;;
        --dir)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            dir="$2"; shift 2 ;;
        --log)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            log="$2"; shift 2 ;;
        --run-id)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            run_id="$2"; shift 2 ;;
        --job-id)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            job_id="$2"; shift 2 ;;
        --try)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            try_n="$2"; shift 2 ;;
        --timeout)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            timeout_s="$2"; shift 2 ;;
        --hang)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            hang_s="$2"; shift 2 ;;
        --lock)
            lock=1; shift ;;
        --vcs-env)
            vcs_env=1; shift ;;
        --questa-session)
            questa_session=$2; shift 2 ;;
        --xezim-cache)
            xezim_cache=$2; shift 2 ;;
        --build-output)
            if [ $# -lt 3 ]; then
                echo "[error] option $1 requires a kind and a path" >&2
                exit 2
            fi
            output_kind="$2"; build_output="$3"; shift 3 ;;
        --b-root)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            b_root="$2"; shift 2 ;;
        --external-pkg)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            external_pkgs+=("$2"); shift 2 ;;
        --setup)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            setup_cmd="$2"; shift 2 ;;
        --pre)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            pre_cmd="$2"; shift 2 ;;
        --post)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            post_cmd="$2"; shift 2 ;;
        --env)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            env_items+=("$2"); shift 2 ;;
        --mem-limit)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            mem_limit="$2"; shift 2 ;;
        --)
            shift
            break ;;
        *)
            echo "[error] unknown option $1" >&2
            exit 2 ;;
    esac
done

if [ $# -eq 0 ]; then
    echo "[error] missing command after --" >&2
    exit 2
fi
cmd=("$@")

case "$kind" in
    build|job) ;;
    *)
        echo "[error] invalid --kind '$kind' (expected build or job)" >&2
        exit 2 ;;
esac

if [ -z "$dir" ]; then
    echo "[error] missing --dir" >&2
    exit 2
fi

if [ -z "$log" ]; then
    case "$kind" in
        build) log="build.log" ;;
        *)     log="sim.log" ;;
    esac
fi

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
case "$script_dir" in
    */.solouvm/gen/bin)
        SOLOUVM_ROOT="$(cd "$script_dir/../../.." && pwd -P)"
        ;;
    *)
        SOLOUVM_ROOT="$(pwd -P)"
        ;;
esac
export SOLOUVM_ROOT

if [ -n "$b_root" ] && { [ "$kind" != "build" ] || [ "$lock" != 1 ] ||
    [ "$b_root" != "$SOLOUVM_ROOT" ]; }; then
    echo "[error] B project root differs from generation; run solouvm gen again" >&2
    exit 2
fi

for pkg_dir in ${external_pkgs[@]+"${external_pkgs[@]}"}; do
    if [ ! -d "$pkg_dir" ] || [ ! -r "$pkg_dir" ] || [ ! -x "$pkg_dir" ]; then
        echo "[error] B package path is unreadable: $pkg_dir" >&2
        exit 2
    fi
done

if ! mkdir -p "$dir" 2>/dev/null; then
    echo "[error] cannot create $dir" >&2
    exit 2
fi
abs_dir="$(cd "$dir" 2>/dev/null && pwd -P)" || {
    echo "[error] cannot create $dir" >&2
    exit 2
}
export SOLOUVM_OUTDIR="$abs_dir"

if [ "$kind" = "job" ]; then
    cmd+=("+SOLOUVM_ROOT=$SOLOUVM_ROOT" "+SOLOUVM_OUTDIR=$abs_dir")
fi

case "$log" in
    /*) log_path="$log" ;;
    *)  log_path="$abs_dir/$log" ;;
esac
facts_path="$abs_dir/job.facts"

timeout_impl=""
timeout_bin=""
forced_impl="${SOLOUVM_TIMEOUT_IMPL:-}"
if [ -n "$forced_impl" ]; then
    case "$forced_impl" in
        timeout)
            timeout_bin=$(command -v timeout 2>/dev/null || true)
            if [ -z "$timeout_bin" ]; then
                echo "[error] SOLOUVM_TIMEOUT_IMPL=timeout: timeout not found" >&2
                exit 2
            fi
            timeout_impl="timeout"
            ;;
        gtimeout)
            timeout_bin=$(command -v gtimeout 2>/dev/null || true)
            if [ -z "$timeout_bin" ]; then
                echo "[error] SOLOUVM_TIMEOUT_IMPL=gtimeout: gtimeout not found" >&2
                exit 2
            fi
            timeout_impl="gtimeout"
            ;;
        builtin)
            timeout_impl="builtin"
            ;;
        *)
            echo "[error] invalid SOLOUVM_TIMEOUT_IMPL '$forced_impl'" >&2
            exit 2
            ;;
    esac
else
    if timeout_bin=$(command -v timeout 2>/dev/null); then
        timeout_impl="timeout"
    elif timeout_bin=$(command -v gtimeout 2>/dev/null); then
        timeout_impl="gtimeout"
    else
        timeout_impl="builtin"
    fi
fi

host=$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo unknown)
lock_dir="${abs_dir}.lock"
lock_held=0
lock_record="$lock_dir/owner.$$.$RANDOM"
child_lock_record="$lock_record.child"
tmp_dir=""
child_pid=""
timeout_wd_pid=""
hang_wd_pid=""
cache_heartbeat=""
child_heartbeat=""
facts_started=0
interrupted=0
start_epoch=0

iso_now() {
    local stamp offset base
    stamp=$(date +%Y-%m-%dT%H:%M:%S%z)
    offset="${stamp#"${stamp%?????}"}"
    base="${stamp%?????}"
    case "$offset" in
        [+-][0-9][0-9][0-9][0-9])
            printf '%s%s:%s\n' "$base" "${offset%??}" "${offset#???}"
            ;;
        *)
            printf '%s%s\n' "$base" "$offset"
            ;;
    esac
}

epoch_now() {
    if [ -n "${EPOCHREALTIME:-}" ]; then
        printf '%s\n' "${EPOCHREALTIME/,/.}"
    else
        local ns
        ns=$(date +%s%N 2>/dev/null || true)
        case "$ns" in
            *[!0-9]*|"") date +%s ;;
            *) LC_ALL=C awk "BEGIN { printf \"%.6f\\n\", $ns / 1000000000 }" ;;
        esac
    fi
}

expand_env_value() {
    local rest="$1" out="" name=""
    while [ -n "$rest" ]; do
        if [[ "$rest" == *'$'* ]]; then
            out+="${rest%%\$*}"
            rest="${rest#*\$}"
            if [[ "$rest" =~ ^\{([A-Za-z_][A-Za-z0-9_]*)\}(.*)$ ]]; then
                name="${BASH_REMATCH[1]}"
                rest="${BASH_REMATCH[2]}"
                if [ "${!name+set}" = "set" ]; then
                    out+="${!name}"
                fi
            elif [[ "$rest" =~ ^([A-Za-z_][A-Za-z0-9_]*)(.*)$ ]]; then
                name="${BASH_REMATCH[1]}"
                rest="${BASH_REMATCH[2]}"
                if [ "${!name+set}" = "set" ]; then
                    out+="${!name}"
                fi
            else
                out+='$'
            fi
        else
            out+="$rest"
            break
        fi
    done
    printf '%s' "$out"
}

stop_watchdogs() {
    if [ -n "${timeout_wd_pid:-}" ]; then
        kill -KILL -"$timeout_wd_pid" 2>/dev/null || true
        wait "$timeout_wd_pid" 2>/dev/null || true
        timeout_wd_pid=""
    fi
    if [ -n "${hang_wd_pid:-}" ]; then
        kill -KILL -"$hang_wd_pid" 2>/dev/null || true
        wait "$hang_wd_pid" 2>/dev/null || true
        hang_wd_pid=""
    fi
}

cleanup_resources() {
    stop_watchdogs
    xezim_cache_unlock
    if [ -n "${tmp_dir:-}" ] && [ -d "$tmp_dir" ]; then
        rm -rf "$tmp_dir" 2>/dev/null || true
    fi
    if [ "${lock_held:-0}" -eq 1 ]; then
        if [ -n "$child_heartbeat" ]; then kill "$child_heartbeat" 2>/dev/null || true; fi
        rm -f "$child_lock_record"
        release_build_lock "$lock_dir" "$lock_record" "$build_heartbeat"
        lock_held=0
    fi
}

on_signal() {
    trap '' TERM INT
    if [ "$interrupted" -eq 1 ]; then
        exit 130
    fi
    interrupted=1
    stop_watchdogs
    if [ -n "${child_pid:-}" ]; then
        kill -TERM -"$child_pid" 2>/dev/null || true
        local grace=0
        while [ "$grace" -lt 10 ] && kill -0 "$child_pid" 2>/dev/null; do
            sleep 0.1
            grace=$((grace + 1))
        done
        if kill -0 "$child_pid" 2>/dev/null; then
            kill -KILL -"$child_pid" 2>/dev/null || true
        fi
        wait "$child_pid" 2>/dev/null || true
        child_pid=""
    fi
    if [ "$facts_started" -eq 1 ]; then
        local end_ep fin_at dur
        end_ep=$(epoch_now)
        fin_at=$(iso_now)
        dur=$(LC_ALL=C awk \
            "BEGIN { d = $end_ep - $start_epoch; if (d < 0) d = 0; printf \"%.3f\", d }")
        {
            printf 'state=interrupted\n'
            printf 'rc=130\n'
            printf 'signal=\n'
            printf 'timed_out=0\n'
            printf 'hung=0\n'
            printf 'finished_at=%s\n' "$fin_at"
            printf 'duration_s=%s\n' "$dur"
        } >> "$facts_path"
    fi
    exit 130
}

trap 'on_signal' TERM INT
trap 'cleanup_resources' EXIT

if [ "$lock" -eq 1 ]; then
    lock_start=$(date +%s)
    until acquire_build_lock "$lock_dir" "$lock_record"; do
        [ "$?" -ne 2 ] || exit 2
        if reap_stale_lock "$lock_dir"; then continue; fi
        if [ -n "$timeout_s" ]; then
            now_s=$(date +%s)
            if LC_ALL=C awk "BEGIN {exit !(($now_s - $lock_start) >= $timeout_s)}"; then
                echo "[error] lock timeout on $lock_dir; run 'solouvm clean --locks'" >&2
                exit 2
            fi
        fi
        sleep 1
    done
    build_heartbeat=$lock_heartbeat_pid
    lock_held=1
    if [ -n "$b_root" ]; then
        stamp="$abs_dir/.b-root"
        if [ -e "$stamp" ] || [ -L "$stamp" ]; then
            if [ ! -f "$stamp" ] || [ "$(cat "$stamp")" != "$b_root" ]; then
                echo "[error] build belongs to another B project root; run solouvm gen again" >&2
                exit 2
            fi
        elif [ -e "$abs_dir/.ok" ] || [ -L "$abs_dir/.ok" ]; then
            echo "[error] build has no B root stamp; run solouvm gen again" >&2
            exit 2
        else
            printf '%s\n' "$b_root" > "$stamp" || exit 2
        fi
    fi
    if [ "$kind" = "build" ] && [ -f "$abs_dir/.ok" ]; then
        exit 0
    fi
fi

if [ "$kind" = "build" ]; then
    rm -f "$abs_dir/.ok"
fi

started_at=$(iso_now)
start_epoch=$(epoch_now)

{
    printf 'schema=1\n'
    printf 'generator=solouvm %s\n' "$GENERATOR_VERSION"
    printf 'kind=%s\n' "$kind"
    printf 'run_id=%s\n' "$run_id"
    printf 'job_id=%s\n' "$job_id"
    printf 'try=%s\n' "$try_n"
    printf 'host=%s\n' "$host"
    printf 'pid=%s\n' "$$"
    printf 'timeout_impl=%s\n' "$timeout_impl"
    printf 'started_at=%s\n' "$started_at"
    printf 'state=running\n'
} > "$facts_path"
facts_started=1

cd "$abs_dir" || {
    echo "[error] cannot enter $abs_dir" >&2
    exit 2
}

: > "$log_path"

hook_rc=0
if [ -n "$questa_session" ]; then
    if ! (
        rm -rf qrun.out && mkdir qrun.out &&
            cp -R "$SOLOUVM_ROOT/$questa_session/." qrun.out/
    ); then
        echo "[error] cannot prepare Questa session in $abs_dir" >&2
        echo "[error] cannot prepare Questa session in $abs_dir" >> "$log_path"
        hook_rc=2
    fi
fi
if [ -n "$setup_cmd" ]; then
    eval "$setup_cmd" >>"$log_path" 2>&1 || hook_rc=$?
fi

if [ "$hook_rc" -eq 0 ] && [ "${#env_items[@]}" -gt 0 ]; then
    for kv in "${env_items[@]}"; do
        env_key="${kv%%=*}"
        env_raw="${kv#*=}"
        env_val=$(expand_env_value "$env_raw")
        export "$env_key=$env_val"
    done
fi

if [ "$hook_rc" -eq 0 ] && [ -n "$pre_cmd" ]; then
    eval "$pre_cmd" >>"$log_path" 2>&1 || hook_rc=$?
fi

if [ "$hook_rc" -eq 0 ] && [ -n "$xezim_cache" ]; then
    cache_shared="$SOLOUVM_ROOT/$xezim_cache"
    cache_guard="$cache_shared.lock"
    cache_owner="$cache_guard/owner.$$.$RANDOM"
    if tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/solouvm_job.XXXXXX"); then
        cache_private="$tmp_dir/xezim.cache"
        if prepare_xezim_cache >>"$log_path" 2>&1; then
            cmd+=(--cache --cache-dir "$cache_private")
        else
            hook_rc=2
        fi
    else
        hook_rc=2
    fi
    if [ "$hook_rc" -ne 0 ]; then
        printf '[error] cannot prepare Xezim cache\n' >> "$log_path"
    fi
fi

rc=0
timed_out=0
hung=0
signal_name=""

if [ "$hook_rc" -ne 0 ]; then
    rc="$hook_rc"
else
    if [ "$vcs_env" -eq 1 ]; then
        vcs_normalized=$(declare -f vcs_environment)
        cmd=(bash -c "$vcs_normalized"$'\n''vcs_environment "$@"' _ "${cmd[@]}")
    fi
    if [ -n "$mem_limit" ]; then
        mem_kb=$(LC_ALL=C awk -v v="$mem_limit" 'BEGIN {
            s = toupper(v);
            if (match(s, /^[0-9]+(\.[0-9]+)?/)) {
                num = substr(s, RSTART, RLENGTH) + 0;
                unit = substr(s, RLENGTH + 1);
                if (unit == "" || unit == "K" || unit == "KB") mul = 1;
                else if (unit == "M" || unit == "MB") mul = 1024;
                else if (unit == "G" || unit == "GB") mul = 1048576;
                else mul = 0;
                if (mul > 0) printf "%.0f", num * mul;
            }
        }')
        if [ -n "$mem_kb" ]; then
            mem_wrap='ulimit -v "$1" 2>/dev/null || true; shift; exec "$@"'
            cmd=("bash" "-c" "$mem_wrap" "_" "$mem_kb" "${cmd[@]}")
        fi
    fi

    if [ -z "$tmp_dir" ]; then
        tmp_dir=$(mktemp -d "${TMPDIR:-/tmp}/solouvm_job.XXXXXX")
    fi
    timeout_flag="$tmp_dir/timed_out"
    hang_flag="$tmp_dir/hung"

    timeout_active=0
    if [ -n "$timeout_s" ] && LC_ALL=C awk "BEGIN {exit !($timeout_s > 0)}"; then
        timeout_active=1
    fi

    if [ "$timeout_active" -eq 1 ] && [ "$timeout_impl" != "builtin" ]; then
        set -m
        "$timeout_bin" --kill-after=10s "$timeout_s" "${cmd[@]}" </dev/null >>"$log_path" 2>&1 &
        child_pid=$!
        set +m
    else
        set -m
        "${cmd[@]}" </dev/null >>"$log_path" 2>&1 &
        child_pid=$!
        set +m
    fi
    if [ "$lock_held" -eq 1 ]; then
        if write_lock_owner "$child_lock_record" "$child_pid"; then
            start_lock_heartbeat "$child_lock_record"
            child_heartbeat=$lock_heartbeat_pid
        else
            rm -f "$child_lock_record"
        fi
    fi

    if [ "$timeout_active" -eq 1 ] && [ "$timeout_impl" = "builtin" ]; then
        set -m
        (
            sleep "$timeout_s"
            if kill -0 "$child_pid" 2>/dev/null; then
                : > "$timeout_flag"
                kill -TERM -"$child_pid" 2>/dev/null || true
                grace=0
                while [ "$grace" -lt 20 ] && kill -0 "$child_pid" 2>/dev/null; do
                    sleep 0.5
                    grace=$((grace + 1))
                done
                if kill -0 "$child_pid" 2>/dev/null; then
                    kill -KILL -"$child_pid" 2>/dev/null || true
                fi
            fi
        ) </dev/null >/dev/null 2>&1 &
        timeout_wd_pid=$!
        set +m
    fi

    if [ -n "$hang_s" ] && LC_ALL=C awk "BEGIN {exit !($hang_s > 0)}"; then
        last_size=$(wc -c < "$log_path" 2>/dev/null || echo 0)
        last_size="${last_size//[[:space:]]/}"
        hang_ms=$(LC_ALL=C awk "BEGIN { printf \"%.0f\", $hang_s * 1000 }")
        set -m
        (
            idle_ms=0
            while kill -0 "$child_pid" 2>/dev/null; do
                sleep 0.5
                if ! kill -0 "$child_pid" 2>/dev/null; then
                    exit 0
                fi
                cur_size=$(wc -c < "$log_path" 2>/dev/null || echo 0)
                cur_size="${cur_size//[[:space:]]/}"
                if [ "$cur_size" != "$last_size" ]; then
                    last_size="$cur_size"
                    idle_ms=0
                else
                    idle_ms=$((idle_ms + 500))
                fi
                if [ "$idle_ms" -ge "$hang_ms" ]; then
                    : > "$hang_flag"
                    kill -TERM -"$child_pid" 2>/dev/null || true
                    grace=0
                    while [ "$grace" -lt 20 ] && kill -0 "$child_pid" 2>/dev/null; do
                        sleep 0.5
                        grace=$((grace + 1))
                    done
                    if kill -0 "$child_pid" 2>/dev/null; then
                        kill -KILL -"$child_pid" 2>/dev/null || true
                    fi
                    exit 0
                fi
            done
        ) </dev/null >/dev/null 2>&1 &
        hang_wd_pid=$!
        set +m
    fi

    wait "$child_pid" || rc=$?
    child_pid=""
    stop_watchdogs

    if [ -f "$hang_flag" ]; then
        hung=1
    elif [ -f "$timeout_flag" ]; then
        timed_out=1
    elif [ "$timeout_active" -eq 1 ] && [ "$timeout_impl" != "builtin" ]; then
        if [ "$rc" -eq 124 ]; then
            timed_out=1
        elif [ "$rc" -eq 137 ]; then
            now_ep=$(epoch_now)
            if LC_ALL=C awk "BEGIN {exit !(($now_ep - $start_epoch) >= $timeout_s)}"; then
                timed_out=1
            fi
        fi
    fi

    if [ "$timed_out" -eq 0 ] && [ "$hung" -eq 0 ] && [ "$rc" -gt 128 ]; then
        sig_num=$((rc - 128))
        if [ "$sig_num" -ge 1 ] && [ "$sig_num" -le 64 ]; then
            raw_sig=$(kill -l "$sig_num" 2>/dev/null || true)
            if [ -n "$raw_sig" ]; then
                signal_name="SIG${raw_sig#SIG}"
            fi
        fi
    fi
fi

if [ -n "$xezim_cache" ] && [ "$rc" -eq 0 ] &&
    [ "$timed_out" -eq 0 ] && [ "$hung" -eq 0 ]; then
    if ! publish_xezim_cache >>"$log_path" 2>&1; then
        printf '[error] cannot publish Xezim cache\n' >> "$log_path"
        rc=2
    fi
fi

if [ -n "$post_cmd" ]; then
    eval "$post_cmd" >>"$log_path" 2>&1 || true
fi

if [ "$kind" = "build" ] && [ "$rc" -eq 0 ] &&
    ! build_output_ready "$abs_dir" "$output_kind" "$build_output"; then
    printf '[error] missing or invalid build output: %s\n' "$build_output" >> "$log_path"
    rc=1
fi

end_epoch=$(epoch_now)
finished_at=$(iso_now)
duration_s=$(LC_ALL=C awk \
    "BEGIN { d = $end_epoch - $start_epoch; if (d < 0) d = 0; printf \"%.3f\", d }")

{
    printf 'state=done\n'
    printf 'rc=%s\n' "$rc"
    printf 'signal=%s\n' "$signal_name"
    printf 'timed_out=%s\n' "$timed_out"
    printf 'hung=%s\n' "$hung"
    printf 'finished_at=%s\n' "$finished_at"
    printf 'duration_s=%s\n' "$duration_s"
} >> "$facts_path"

if [ "$kind" = "build" ] && [ "$rc" -eq 0 ]; then
    : > "$abs_dir/.ok" || exit 2
fi

if [ "$kind" = "job" ]; then
    exit 0
fi
exit "$rc"
"""
)

LIB_READY_SH = (
    BUILD_OUTPUT_READY_SH
    + r"""
root=$1
outputs_count=$2
shift 2
outputs=()
while [ "$outputs_count" -gt 0 ]; do
    outputs+=("$1")
    shift
    outputs_count=$((outputs_count - 1))
done

content_ready() {
    [ -z "${2:-}" ] || { [ -r "$1/.content-key" ] && [ "$(cat "$1/.content-key")" = "$2" ]; }
}

lib_ready() {
    local directory=${1%%=*} output expected=
    if [[ $1 == *=* ]]; then expected=${1#*=}; fi
    [ -f "$directory/.ok" ] && [ -r "$directory/.b-root" ] &&
        [ "$(cat "$directory/.b-root")" = "$root" ] &&
        content_ready "$directory" "$expected" || return 1
    for output in ${outputs[@]+"${outputs[@]}"}; do
        [ -e "$directory/$output" ] || return 1
    done
}

requires_libraries() {
    local directory
    for directory in "$@"; do
        lib_ready "$directory" || return 1
    done
}

library_signatures() {
    local directory
    for directory in "$@"; do
        printf '%s\t' "$directory"
        directory=${directory%%=*}
        if [ -r "$directory/job.facts" ]; then
            cksum < "$directory/job.facts" || return 1
        else
            printf '%s\n' '-'
        fi
    done
}

main_ready() {
    local directory=$1 signatures
    shift
    [ -f "$directory/.ok" ] && [ -r "$directory/.b-root" ] &&
        [ "$(cat "$directory/.b-root")" = "$root" ] &&
        content_ready "$directory" "${revision:-}" || return 1
    if [ "${reuse:-0}" -eq 1 ]; then
        build_output_ready "$directory" "$output_kind" "$build_output" || return 1
        [ "$#" -ne 0 ] || return 0
    fi
    [ -f "$directory/.libs-ready" ] || return 1
    requires_libraries "$@" || return 1
    signatures=$(library_signatures "$@") || return 1
    [ "$(cat "$directory/.libs-ready")" = "$signatures" ]
}
"""
)

LIB_JOB_SH = (
    "#!/usr/bin/env bash\nset -eu\nmode=$1\nshift\n"
    + VCS_ENV_SH
    + r"""
reuse=0
force_rebuild=0
fresh_build=0
rebuild_once=0
revision=
native_inputs=
invalidate_directory=
reuse_warning=
hook_key=
if [ "$mode" = native-tool ]; then
    tool=$1
    shift
    flags=()
    case "$tool:${SOLOUVM_NATIVE_REBUILD:-0}" in
        vcs:1) flags=(-noIncrComp) ;;
        vcs:*) flags=("-Mdir=$PWD/csrc" -Mupdate) ;;
        questa:1) flags=(-noincr) ;;
        questa:*) if [ "${SOLOUVM_LIBRARY_COLD:-0}" -eq 1 ]; then flags=(-noincr); fi ;;
        xezim:*) export XEZIM_NO_CACHE=1 ;;
        verilator:*)
            if [ "${SOLOUVM_NATIVE_REBUILD:-0}" = 1 ]; then export CCACHE_RECACHE=1; fi
            if [ -z "${OBJCACHE+x}" ] && command -v ccache >/dev/null 2>&1; then
                export OBJCACHE=ccache
            fi ;;
    esac
    if [ "$tool" = vcs ]; then
        vcs_environment "$@" ${flags[@]+"${flags[@]}"}
        exit
    fi
    exec "$@" ${flags[@]+"${flags[@]}"}
fi
while :; do
    case "${1:-}" in
        --rebuild) rebuild_once=1; shift ;;
        --rebuild-now) force_rebuild=1; shift ;;
        --fresh-build) fresh_build=1; shift ;;
        --hook-key) hook_key=$2; shift 2 ;;
        --invalidate-build) invalidate_directory=$2; shift 2 ;;
        --content-key) revision=$2; shift 2 ;;
        --native-inputs) native_inputs=$2; shift 2 ;;
        *) break ;;
    esac
done
if [ "${1:-}" = --reuse ]; then
    reuse=1
    output_kind=$2
    build_output=$3
    receipt=$4
    reuse_warning=$5
    rebuilt="${receipt%/*}/.rebuilt/${receipt##*/}"
    shift 5
fi
if [[ "$hook_key" == *:trust-no-output ]] && [ -n "$revision" ]; then
    hook_key=
    if [ "$fresh_build" -eq 0 ]; then force_rebuild=1; fi
fi
if [ -n "$hook_key" ]; then
    fresh_build=0
fi
"""
    + LIB_READY_SH
    + BUILD_LOCK_SH
    + r"""
mode_directory=$1
shift
case "$mode" in
    ready) lib_ready "$mode_directory"; exit ;;
    main-ready) main_ready "$mode_directory" "$@"; exit ;;
    work)
        cd .work
        "$@"
        for output in ${outputs[@]+"${outputs[@]}"}; do
            if [ ! -e "../$output" ]; then
                printf 'Library compiler did not produce %s\n' "$output" >&2
                exit 1
            fi
        done
        exit 0 ;;
esac

if [ "$mode" = ready-marker ]; then
    requires_libraries "$@"
    exit 0
fi

limit=$1
shift
dependencies=()
while [ "$1" != -- ]; do
    dependencies+=("$1")
    shift
done
shift

infra() {
    printf 'SOLOUVM-LIB-INFRA: %s (%s)\n' "$*" "$mode_directory" >&2
    exit 2
}

[ "$(pwd -P)" = "$root" ] || infra "unexpected B project root"
host=$(hostname -s 2>/dev/null || hostname)
host=${host%%.*}
deadline=$((SECONDS + limit))
guard=
users=()
user_heartbeats=()
lock_build() {
    local candidate="$1.guard.lock" record
    record="$candidate/owner.$$.$RANDOM"
    until acquire_build_lock "$candidate" "$record"; do
        [ "$?" -eq 1 ] && [ ! -L "$candidate" ] ||
            infra "cannot create build guard $candidate"
        if [ ! -d "$candidate" ] && [ ! -w "${candidate%/*}" ]; then
            infra "cannot create build guard $candidate"
        fi
        if reap_stale_lock "$candidate"; then
            continue
        fi
        [ "$SECONDS" -lt "$deadline" ] || infra "build guard timed out: $candidate"
        sleep 0.1
    done
    guard=$candidate
    guard_record=$record
    guard_heartbeat=$lock_heartbeat_pid
}

unlock_build() {
    if [ -n "$guard" ]; then
        release_build_lock "$guard" "$guard_record" "$guard_heartbeat"
        guard=
    fi
}

cleanup() {
    local user heartbeat
    for heartbeat in ${user_heartbeats[@]+"${user_heartbeats[@]}"}; do
        kill "$heartbeat" 2>/dev/null || true
    done
    for user in ${users[@]+"${users[@]}"}; do
        rm -f "$user"
    done
    unlock_build
}
trap cleanup EXIT
trap 'exit 130' INT TERM

register_user() {
    local directory=$1 user
    mkdir -p "$directory/.users"
    user="$directory/.users/$host.$$.$RANDOM"
    write_lock_owner "$user" "$$" || infra "cannot register build user"
    start_lock_heartbeat "$user"
    user_heartbeats+=("$lock_heartbeat_pid")
    users+=("$user")
}

wait_for_users() {
    local directory=$1 user
    while compgen -G "$directory/.users/*" >/dev/null; do
        for user in "$directory"/.users/*; do
            if lock_owner_dead "$user"; then
                rm -f -- "$user"
            fi
        done
        compgen -G "$directory/.users/*" >/dev/null || break
        [ "$SECONDS" -lt "$deadline" ] || infra "build still in use"
        sleep 0.1
    done
}

record_reuse() {
    local temporary warning="$reuse_warning"
    [ "$reuse" -eq 1 ] && [ ! -f "$receipt" ] || return 0
    if [ "${1:-}" != warm ] && [ -r "$mode_directory/.reuse-built" ] &&
        [ "$(cat "$mode_directory/.reuse-built")" = "$receipt" ]; then
        return 0
    fi
    mkdir -p "$(dirname "$receipt")"
    temporary="${receipt%/*}/.${receipt##*/}.$$"
    if [[ "$hook_key" == *:trust-no-output ]]; then
        warning="${warning:+$warning$'\n'}hooks.pre_build.trust_no_output reused $mode_directory"
        warning+=" (hook_key=$hook_key)"
    fi
    printf '%s\n' "$warning" > "$temporary"
    mv -f "$temporary" "$receipt"
    if [ -n "$reuse_warning" ]; then
        printf '[warn] %s\n' "$reuse_warning" >&2
    fi
}

read_reuse_warning() {
    local previous=
    if [ -f "$warning_file" ]; then
        previous=$(cat "$warning_file")
    fi
    if [ -n "$previous" ] && [ "$previous" != "$reuse_warning" ]; then
        reuse_warning="$previous${reuse_warning:+ // $reuse_warning}"
    fi
}

persist_reuse_warning() {
    if [ -n "$reuse_warning" ]; then
        printf '%s\n' "$reuse_warning" > "$warning_file.$$"
        mv -f "$warning_file.$$" "$warning_file"
    else
        rm -f "$warning_file"
    fi
}

snapshot_native() {
    local line path directory stamp digest physical kind=check
    local hash=(sha1sum)
    local snapshot_hash=(sha256sum)
    if ! command -v sha1sum >/dev/null 2>&1; then hash=(shasum -a 1); fi
    if ! command -v sha256sum >/dev/null 2>&1; then snapshot_hash=(shasum -a 256); fi
    while IFS= read -r line; do
        if [ -z "$line" ]; then kind=input; continue; fi
        path="./${line#*$'\t'}"
        if [[ $line == "-"$'\t'* ]]; then
            if [ -e "$path" ] || [ -L "$path" ]; then
                printf 'Unexpected input on B: %s\n' "$path" >&2
                return 1
            fi
            printf 'check\t-\t-\t%s\n' "${path#./}"
            continue
        fi
        [ -f "$path" ] && [ ! -L "$path" ] || return 1
        directory=${path%/*}
        physical=$(cd -P -- "$directory" && pwd -P) || return 1
        [ "$physical" = "$root${directory#.}" ] || return 1
        digest=$("${hash[@]}" < "$path") || return 1
        [ "${digest%% *}" = "${line%%$'\t'*}" ] || {
            printf 'Input fingerprint mismatch: %s\n' "$path" >&2
            return 1
        }
        digest=$("${snapshot_hash[@]}" < "$path") || return 1
        stamp=$(file_second "$path") || return 1
        printf '%s\t%s\t%s\t%s\n' "$kind" "${digest%% *}" "$stamp" "${path#./}"
    done < "$native_inputs"
}

native_ready=0
native_watermark=0
native_clock=0
native_touch_stamp=0
native_snapshot=
native_delta=
native_reason=
native_action=cold
touched=()
native_state="$mode_directory/.native-state"
warning_file="$mode_directory/.reuse-unverified"

prepare_native() {
    local now previous previous_fingerprint sync_changes status=0
    [ -n "$revision" ] || return 0
    if [ -n "$native_inputs" ]; then
        if ! native_snapshot=$(snapshot_native); then
            rm -f "$mode_directory/.ok" "${receipt%/*}/.ready/${receipt##*/}"
            infra "B inputs differ from the generated plan"
        fi
    fi
    if [ "$force_rebuild" -eq 1 ]; then
        native_reason="forced rebuild"
    elif [ -n "$reuse_warning" ]; then
        native_reason="unverified inputs"
    elif [ -z "$native_inputs" ] || [ ! -r "$native_state" ]; then
        native_reason="no successful native build"
    else
        read -r previous < "$native_state" || previous=
        previous_fingerprint=$(sed -n '2s/^fingerprint=//p' "$native_state")
        if [[ ! $previous =~ ^watermark=([0-9]+)$ ]] ||
            ! grep -Fxq 'snapshot=sha256' "$native_state" ||
            [ -z "$previous_fingerprint" ] ||
            ! content_ready "$mode_directory" "$previous_fingerprint"; then
            native_reason="invalid native state"
            return 0
        fi
        native_watermark=${BASH_REMATCH[1]}
        native_clock=$(sed -n 's/^clock=//p' "$native_state" | head -n 1)
        if [[ ! $native_clock =~ ^[0-9]+$ ]]; then
            native_clock=$native_watermark
        fi
        now=$(date +%s)
        if [ "$now" -lt "$native_clock" ]; then
            native_reason="B clock moved backward"
            return 0
        fi
        sync_changes="${native_inputs%%/native-inputs/*}/native-sync-changes"
        [ -r "$sync_changes" ] || sync_changes=/dev/null
        native_delta=$(awk -F '\t' '
            FILENAME == ARGV[1] {
                if ($1 == "input" || $1 == "check") {
                    path = substr($0, length($1) + length($2) + length($3) + 4)
                    if ($1 == "input") {
                        paths[++count] = path
                        hashes[path] = $2
                        stamps[path] = $3
                    } else {
                        checks[path] = $2
                        ++check_count
                    }
                }
                next
            }
            FILENAME == ARGV[2] {
                path = substr($0, length($1) + 2)
                if ($1 == "deleted") deleted[path] = 1
                if ($1 == "transferred") transferred[path] = 1
                next
            }
            {
                path = substr($0, length($1) + length($2) + length($3) + 4)
                if ($1 == "check") {
                    if (!(path in checks) || checks[path] != $2 || deleted[path]) changed_check = 1
                    ++checks_seen
                    next
                }
                if (path != paths[++seen] || deleted[path]) changed_list = 1
                if (hashes[path] != $2 || stamps[path] != $3 || transferred[path])
                    print stamps[path] "\t" path
            }
            END {
                if (changed_list || seen != count) exit 1
                if (changed_check || checks_seen != check_count) exit 2
            }
        ' "$native_state" "$sync_changes" <(if [ -n "$native_snapshot" ]; then
            printf '%s\n' "$native_snapshot"
        fi)) || status=$?
        case $status in
            0) ;;
            1) native_reason="source list changed (addition, removal, rename or reordering)"
               return 0 ;;
            2) native_reason="include, search or generated input changed"; return 0 ;;
            *) infra "cannot compare native build snapshots" ;;
        esac
        native_ready=1
    fi
}

touch_native() {
    local stamp line path previous
    [ "$keep_native" -eq 1 ] || return 0
    if [ -z "$native_delta" ]; then
        keep_native=0
        native_reason="changed revision has no verified source delta"
        return 0
    fi
    stamp=$(date +%s)
    if [ "$stamp" -lt "$native_clock" ]; then
        keep_native=0
        native_reason="B clock moved backward"
        return 0
    fi
    if [ "$stamp" -le "$native_watermark" ]; then stamp=$((native_watermark + 1)); fi
    while IFS= read -r line; do
        previous=${line%%$'\t'*}
        if [ "$stamp" -le "$previous" ]; then
            keep_native=0
            native_reason="input timestamp exceeds the safe touch time"
            return 0
        fi
    done <<< "$native_delta"
    while IFS= read -r line; do
        path="./${line#*$'\t'}"
        if ! touch -m -d "@$stamp" -- "$path" 2>/dev/null; then
            TZ=UTC touch -m -t "$(date -ur "$stamp" +%Y%m%d%H%M.%S)" "$path"
        fi
        [ "$(file_second "$path")" = "$stamp" ] || infra "cannot align input timestamp: $path"
        touched+=("${path#./}")
    done <<< "$native_delta"
    native_touch_stamp=$stamp
    native_snapshot=$(snapshot_native) || infra "cannot verify touched inputs"
    native_action=incremental
}

write_native_facts() {
    local target=$1 temporary="$1.$$" path
    {
        printf 'watermark=%s\nfingerprint=%s\naction=%s\n' \
            "$native_watermark" "$revision" "$native_action"
        if [ -n "$native_reason" ]; then printf 'reason=%s\n' "$native_reason"; fi
        for path in ${touched[@]+"${touched[@]}"}; do printf 'touched\t%s\n' "$path"; done
        printf 'clock=%s\nsnapshot=sha256\n' "$native_clock"
        if [ -n "$native_snapshot" ]; then printf '%s\n' "$native_snapshot"; fi
    } > "$temporary"
    mv -f "$temporary" "$target"
}

record_native_ready() {
    local facts ready current now
    [ -n "$revision" ] || return 0
    if [ "$native_action" != reuse ]; then
        if [ -n "$native_inputs" ]; then
            if ! current=$(snapshot_native) || [ "$current" != "$native_snapshot" ]; then
                rm -f "$mode_directory/.ok"
                infra "B inputs changed during compilation"
            fi
        fi
        now=$(date +%s)
        native_clock=$now
        if [ "$native_touch_stamp" -gt "$now" ]; then
            native_watermark=$native_touch_stamp
        else
            native_watermark=$now
        fi
        write_native_facts "$native_state"
        printf '%s\n' "$revision" > "$mode_directory/.content-key.$$"
        mv -f "$mode_directory/.content-key.$$" "$mode_directory/.content-key"
    fi
    facts="${receipt%/*}/.native"
    ready="${receipt%/*}/.ready"
    mkdir -p "$facts" "$ready"
    if [ "$native_action" != reuse ] || [ ! -f "$facts/${receipt##*/}" ]; then
        write_native_facts "$facts/${receipt##*/}"
    fi
    : > "$ready/${receipt##*/}"
}

hook_key_matches() {
    local stamp="$1/.build-hook-key"
    [ -r "$stamp" ] && [ "$(cat "$stamp" 2>/dev/null)" = "$hook_key" ]
}

fresh_build_matches() {
    local directory=$1 expected_receipt=$2
    [ ! -e "$directory/.build-hook-key" ] && [ ! -L "$directory/.build-hook-key" ] &&
        [ -f "$directory/.reuse-built" ] && [ ! -L "$directory/.reuse-built" ] &&
        [ "$(cat "$directory/.reuse-built" 2>/dev/null)" = "$expected_receipt" ]
}

for dependency in ${dependencies[@]+"${dependencies[@]}"}; do
    directory=${dependency%%=*}
    lock_build "$directory"
    lib_ready "$dependency" || infra "dependency missing: $dependency"
    if [ -n "$hook_key" ]; then
        hook_key_matches "$directory" ||
            infra "dependency .build-hook-key missing or mismatched: $dependency"
    elif [ "$fresh_build" -eq 1 ] ||
        { [ "$mode" = consume ] && [ "$force_rebuild" -eq 1 ]; }; then
        library=${directory%/*/*/*}
        fresh_build_matches "$directory" "${receipt%/*}/lib-${library##*/}" ||
            infra "expected a fresh dependency build for this run: $dependency"
    fi
    register_user "$directory"
    unlock_build
done

if [ "$mode" = consume ]; then
    if [ "$reuse" -eq 1 ]; then
        lock_build "$mode_directory"
        main_ready "$mode_directory" ${dependencies[@]+"${dependencies[@]}"} ||
            infra "build output missing or invalid"
        if [ -n "$hook_key" ]; then
            hook_key_matches "$mode_directory" || infra ".build-hook-key missing or mismatched"
        elif [ "$fresh_build" -eq 1 ] || [ "$force_rebuild" -eq 1 ]; then
            fresh_build_matches "$mode_directory" "$receipt" ||
                infra "expected a fresh build for this run"
        fi
        register_user "$mode_directory"
        unlock_build
    fi
    "$@"
    exit
fi
wait_for_worker() {
    local worker_lock="$1.lock"
    while [ -e "$worker_lock" ] || [ -L "$worker_lock" ]; do
        if reap_stale_lock "$worker_lock"; then
            continue
        fi
        [ "$SECONDS" -lt "$deadline" ] || infra "build worker still locked"
        sleep 0.1
    done
}

if [ "$fresh_build" -eq 0 ] &&
    [ -n "$invalidate_directory" ] && [ "$invalidate_directory" != "$mode_directory" ] &&
    [ ! -f "$rebuilt" ] && [ -d "$invalidate_directory" ]; then
    lock_build "$invalidate_directory"
    wait_for_worker "$invalidate_directory"
    wait_for_users "$invalidate_directory"
    if [ ! -f "$invalidate_directory/.b-root" ] ||
        [ "$(cat "$invalidate_directory/.b-root")" = "$root" ]; then
        rm -f "$invalidate_directory"/{.ok,.content-key,.native-state}
    fi
    unlock_build
fi
lock_build "$mode_directory"
if [ "$reuse" -eq 1 ]; then
    wait_for_worker "$mode_directory"
fi
if [ "$mode" = clean ]; then
    [ ! -e "$mode_directory.lock" ] || infra "build still locked"
    wait_for_users "$mode_directory"
    rm -rf -- "$mode_directory"
    exit 0
fi
if [ -e "$mode_directory/.b-root" ] &&
    [ "$(cat "$mode_directory/.b-root")" != "$root" ]; then
    infra "build directory belongs to another B root"
fi
requires_libraries ${dependencies[@]+"${dependencies[@]}"} || infra "dependency missing"
if [ "$fresh_build" -eq 1 ]; then
    fresh_build_matches "$mode_directory" "$receipt" ||
        infra "expected a fresh build for this run"
    if [ "$mode" = library ]; then
        lib_ready "$mode_directory${revision:+=$revision}" &&
            [ -r "$mode_directory/.work/.lib-refs" ] &&
            [ "$(cat "$mode_directory/.work/.lib-refs")" = \
                "$(library_signatures ${dependencies[@]+"${dependencies[@]}"})" ] ||
            infra "library build output missing or invalid"
    else
        main_ready "$mode_directory" ${dependencies[@]+"${dependencies[@]}"} ||
            infra "build output missing or invalid"
    fi
    exit 0
fi
if [ "$rebuild_once" -eq 1 ] && [ ! -f "$rebuilt" ]; then
    force_rebuild=1
fi
hook_key_file="$mode_directory/.build-hook-key"
if [ -n "$hook_key" ] && ! hook_key_matches "$mode_directory"; then
    if [ "$force_rebuild" -eq 0 ] && [ -f "$mode_directory/.ok" ]; then
        reason="mismatched"
        if [ ! -r "$hook_key_file" ]; then reason="missing or unreadable"; fi
        printf '[warn] %s: .build-hook-key %s; rebuilding\n' "$mode_directory" "$reason" >&2
    fi
    force_rebuild=1
fi
prepare_native

keep_native=0
allow_hit=0
if [ "$force_rebuild" -eq 0 ] && { [ -z "$revision" ] || [ "$native_ready" -eq 1 ]; }; then
    allow_hit=1
fi
if [ "$mode" = library ]; then
    signatures=$(library_signatures ${dependencies[@]+"${dependencies[@]}"} )
    if [ "$allow_hit" -eq 1 ] && lib_ready "$mode_directory" &&
        [ -r "$mode_directory/.work/.lib-refs" ] &&
        [ "$(cat "$mode_directory/.work/.lib-refs")" = "$signatures" ]; then
        if content_ready "$mode_directory" "$revision"; then
            read_reuse_warning
            persist_reuse_warning
            record_reuse
            native_action=reuse
            record_native_ready
            exit 0
        fi
        if [ -s "$mode_directory/.content-key" ]; then keep_native=1; fi
    fi
    [ -r "$mode_directory/filelist.f" ] || infra "missing filelist.f"
    wait_for_users "$mode_directory"
    rm -f "$mode_directory/.ok"
    touch_native
    if [ "$keep_native" -eq 0 ]; then
        rm -rf "$mode_directory/.work"
    fi
    rm -f "$mode_directory/job.facts"
    mkdir -p "$mode_directory/.work" || infra "cannot create library work directory"
    printf '%s\n' "$signatures" > "$mode_directory/.work/.lib-refs"
elif [ "$allow_hit" -eq 1 ] &&
    main_ready "$mode_directory" ${dependencies[@]+"${dependencies[@]}"}; then
    read_reuse_warning
    persist_reuse_warning
    record_reuse
    native_action=reuse
    record_native_ready
    exit 0
else
    if [ -n "$revision" ] && [ -s "$mode_directory/.content-key" ] &&
        [ "$native_ready" -eq 1 ] &&
        ( revision=; main_ready "$mode_directory" ${dependencies[@]+"${dependencies[@]}"} ); then
        keep_native=1
    fi
    if [ "$reuse" -eq 1 ]; then
        wait_for_users "$mode_directory"
    fi
    rm -f "$mode_directory/.ok"
    touch_native
    if [ "$reuse" -eq 1 ] && [ "$keep_native" -eq 0 ]; then
        shopt -s nullglob dotglob
        for entry in "$mode_directory"/*; do
            case "${entry##*/}" in
                .b-root|.users|filelist*.f|filelist.f.README) ;;
                synopsys_sim.setup|solouvm-modelsim.ini) ;;
                *) rm -rf -- "$entry" ;;
            esac
        done
        shopt -u nullglob dotglob
    fi
    temporary="$mode_directory/.libs-ready.$$"
    library_signatures ${dependencies[@]+"${dependencies[@]}"} > "$temporary"
    mv -f "$temporary" "$mode_directory/.libs-ready"
fi
if [ "$reuse" -eq 1 ]; then
    if [[ "$hook_key" != *:trust-no-output ]]; then
        rm -f -- "$receipt"
    fi
    rm -f -- "$hook_key_file" "$mode_directory/.reuse-built"
fi
if [ -n "$revision" ]; then
    rm -f -- "${receipt%/*}/.ready/${receipt##*/}"
    rm -f "$mode_directory/.content-key" "$native_state"
    printf '[native] %s%s\n' "$native_action" "${native_reason:+ ($native_reason)}"
fi
export SOLOUVM_NATIVE_REBUILD=$((rebuild_once * force_rebuild))
if [ "$SOLOUVM_NATIVE_REBUILD" -eq 1 ] && [ -n "${receipt:-}" ]; then
    export SOLOUVM_UVM_REBUILD_MARKER="$root/${receipt%/*}/.rebuilt/.uvm"
fi
export SOLOUVM_LIBRARY_COLD=0
if [ "$mode" = library ] || [ -n "${dependencies[0]:-}" ]; then
    export SOLOUVM_LIBRARY_COLD=$((1 - keep_native))
fi
"$@"
if [ "$reuse" -eq 1 ]; then
    if [ "$keep_native" -eq 1 ]; then
        read_reuse_warning
    fi
    persist_reuse_warning
fi
record_native_ready
if [ "$reuse" -eq 1 ]; then
    printf '%s\n' "$receipt" > "$mode_directory/.reuse-built.$$"
    mv -f "$mode_directory/.reuse-built.$$" "$mode_directory/.reuse-built"
fi
if [ -n "$hook_key" ]; then
    printf '%s\n' "$hook_key" > "$hook_key_file.$$"
    mv -f "$hook_key_file.$$" "$hook_key_file"
fi
if [ "$keep_native" -eq 1 ] && [ -n "$reuse_warning" ]; then
    record_reuse warm
fi
if [ "$rebuild_once" -eq 1 ] && [ "$force_rebuild" -eq 1 ]; then
    mkdir -p "${rebuilt%/*}"
    : > "$rebuilt"
fi
"""
)

FAKE_LIB_SH = r"""#!/usr/bin/env bash
set -eu
kind=$1
shift
if [ "$kind" = library ]; then
    lib=$1
    filelist=$2
    shift 2
    test -r "$filelist"
fi
while [ "$1" != -- ]; do
    ref=$1
    shift
    directory=${ref%/.work/library.out}
    if ! [ -r "$ref" ] || ! grep -Fxq "key=${directory##*/}" "$ref"; then
        echo "FAKE-ERROR: invalid library reference $ref" >&2
        exit 1
    fi
    printf 'consumed library %s\n' "$ref"
done
shift
if [ "$kind" = main ]; then
    exec "$@"
fi
printf 'library %s started\n' "$lib"
if [ "${SOLOUVM_FAKE_LIB_FAIL:-}" = "$lib" ]; then
    echo "FAKE-ERROR: injected library failure for $lib" >&2
    exit 1
fi
if [ -n "${SOLOUVM_FAKE_LIB_BARRIER:-}" ]; then
    barrier=$SOLOUVM_FAKE_LIB_BARRIER
    mkdir -p "$barrier"
    touch "$barrier/$lib"
    deadline=$((SECONDS + ${SOLOUVM_FAKE_LIB_BARRIER_TIMEOUT:-5}))
    while [ "$(find "$barrier" -type f | wc -l)" -lt "${SOLOUVM_FAKE_LIB_PARTIES:-2}" ]; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "FAKE-ERROR: library handshake timed out for $lib" >&2
            exit 1
        fi
        sleep 0.05
    done
fi
if [ "${SOLOUVM_FAKE_LIB_NO_OUTPUT:-}" != "$lib" ]; then
    directory=$(cd .. && pwd -P)
    printf 'library=%s\nkey=%s\n' "$lib" "${directory##*/}" > library.out
fi
"""

VCS_LIB_SH = (
    r"""#!/usr/bin/env bash
set -eu
kind=$1
shift

lib=""
filelist=""
top=""
simv=""
ntb_opts=()
extra=()
uvm_args=()
native=0

while [ $# -gt 0 ]; do
    case "$1" in
        -work) lib=$2; shift 2 ;;
        -f) filelist=$2; shift 2 ;;
        -top) top=$2; shift 2 ;;
        -o) simv=$2; shift 2 ;;
        --native-incremental) native=1; shift ;;
        --ntb)
            shift
            while [ $# -gt 0 ] && [ "$1" != -- ]; do
                ntb_opts+=("$1")
                shift
            done
            if [ $# -gt 0 ] && [ "$1" = -- ]; then
                shift
            fi
            while [ "${1:-}" = --uvm-arg ]; do
                uvm_args+=("$2")
                shift 2
            done
            extra=("$@")
            break ;;
        *)
            echo "VCS-LIB-ERROR: unexpected argument $1" >&2
            exit 2 ;;
    esac
done
analysis_flags=()
link_flags=()
if [ "$native" -eq 1 ]; then
    if [ "${SOLOUVM_NATIVE_REBUILD:-0}" -eq 1 ]; then
        link_flags=(-noIncrComp)
    else
        analysis_flags=(-incr_vlogan)
        link_flags=("-Mdir=$PWD/csrc" -Mupdate)
    fi
fi
"""
    + VCS_ENV_SH
    + BUILD_LOCK_SH
    + r"""
uvm_lock=""
cleanup_uvm_lock() {
    if [ -n "$uvm_lock" ]; then
        release_build_lock "$uvm_lock" "$uvm_record" "$uvm_heartbeat"
        uvm_lock=""
    fi
}
trap cleanup_uvm_lock EXIT
trap 'exit 130' INT TERM

ensure_uvm_lib() {
    local setup_file=$1 line uvm_lib uvm_compiled uvm_root deadline index value
    local builtin_uvm=false rebuild_uvm=0 uvm_rebuilt_marker=""
    for ((index = 0; index < ${#ntb_opts[@]}; index++)); do
        case "${ntb_opts[$index]}" in
            -ntb_opts) value=${ntb_opts[$((index + 1))]-} ;;
            -ntb_opts=*) value=${ntb_opts[$index]#-ntb_opts=} ;;
            *) continue ;;
        esac
        case "$value" in
            uvm|uvm-*) builtin_uvm=true; break ;;
        esac
    done
    "$builtin_uvm" || return 0
    [ -r "$setup_file" ] || return 0
    uvm_lib=""
    uvm_compiled=""
    while IFS= read -r line; do
        case "$line" in
            uvm\ :\ *|_solouvm_uvm\ :\ *)
                uvm_lib=${line%% : *}
                uvm_compiled=${line#* : }
                break ;;
        esac
    done < "$setup_file"
    [ -n "$uvm_lib" ] && [ -n "$uvm_compiled" ] || return 0
    uvm_root=${uvm_compiled%/.work/compiled}
    if [ "${SOLOUVM_NATIVE_REBUILD:-0}" -eq 1 ]; then
        uvm_rebuilt_marker="${SOLOUVM_UVM_REBUILD_MARKER:-}"
        if [ -z "$uvm_rebuilt_marker" ] || [ ! -f "$uvm_rebuilt_marker" ]; then
            rebuild_uvm=1
        fi
    fi
    if [ "$rebuild_uvm" -eq 0 ] && [ -f "$uvm_root/.ok" ] && [ -d "$uvm_compiled" ]; then
        return 0
    fi
    mkdir -p "$(dirname "$uvm_root")"
    deadline=$((SECONDS + 300))
    uvm_record="$uvm_root.lock/owner.$$.$RANDOM"
    until acquire_build_lock "$uvm_root.lock" "$uvm_record"; do
        [ "$?" -ne 2 ] || return 2
        if reap_stale_lock "$uvm_root.lock"; then
            continue
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "VCS-LIB-ERROR: timed out waiting for UVM library lock $uvm_root.lock" >&2
            exit 2
        fi
        sleep 0.1
    done
    uvm_lock="$uvm_root.lock"
    uvm_heartbeat=$lock_heartbeat_pid
    if [ "$rebuild_uvm" -eq 1 ] && [ -n "$uvm_rebuilt_marker" ] &&
        [ -f "$uvm_rebuilt_marker" ]; then
        rebuild_uvm=0
    fi
    if [ "$rebuild_uvm" -eq 1 ] || [ ! -f "$uvm_root/.ok" ] || [ ! -d "$uvm_compiled" ]; then
        rm -rf "$uvm_root/.work" "$uvm_root/.ok"
        mkdir -p "$uvm_root/.work"
        printf 'WORK > %s\n%s : ./compiled\n' "$uvm_lib" "$uvm_lib" > "$uvm_root/synopsys_sim.setup"
        printf '+ vlogan -full64 -sverilog -kdb -timescale=1ns/1ps %s -work %s\n' \
            "${ntb_opts[*]}" "$uvm_lib"
        (
            cd "$uvm_root/.work"
            SYNOPSYS_SIM_SETUP=../synopsys_sim.setup vcs_environment \
                vlogan -full64 -sverilog -kdb -timescale=1ns/1ps \
                "${ntb_opts[@]}" -work "$uvm_lib" \
                ${uvm_args[@]+"${uvm_args[@]}"}
        )
        if [ ! -d "$uvm_compiled" ]; then
            echo "VCS-LIB-ERROR: compiler did not produce $uvm_compiled" >&2
            return 1
        fi
        : > "$uvm_root/.ok"
        if [ -n "$uvm_rebuilt_marker" ]; then
            mkdir -p "${uvm_rebuilt_marker%/*}"
            : > "$uvm_rebuilt_marker"
        fi
    fi
    cleanup_uvm_lock
}

if [ "$kind" = library ]; then
    ensure_uvm_lib ../synopsys_sim.setup
    printf '+ vlogan -full64 -sverilog -kdb -timescale=1ns/1ps %s %s -work %s -f %s\n' \
        "${analysis_flags[*]-}" "${ntb_opts[*]-}" "$lib" "$filelist"
    SYNOPSYS_SIM_SETUP=../synopsys_sim.setup vcs_environment \
        vlogan -full64 -sverilog -kdb -timescale=1ns/1ps \
        ${analysis_flags[@]+"${analysis_flags[@]}"} \
        ${ntb_opts[@]+"${ntb_opts[@]}"} \
        -work "$lib" -f "$filelist" \
        ${extra[@]+"${extra[@]}"}
    exit
fi

if [ "$kind" = main ]; then
    ensure_uvm_lib ./synopsys_sim.setup
    vlogan_extra=()
    vcs_extra=()
    i=0
    while [ "$i" -lt "${#extra[@]}" ]; do
        tok=${extra[$i]}
        group=("$tok")
        case "$tok" in
            __VALUE_FLAGS__)
                if [ "$((i + 1))" -ge "${#extra[@]}" ]; then
                    echo "VCS-LIB-ERROR: $tok needs an argument" >&2
                    exit 2
                fi
                i=$((i + 1))
                group+=("${extra[$i]}") ;;
        esac
        case "$tok" in
            __SHARED_OPTIONS__)
                vlogan_extra+=("${group[@]}")
                vcs_extra+=("${group[@]}") ;;
            __ANALYSIS_OPTIONS__)
                vlogan_extra+=("${group[@]}") ;;
            -*|+*)
                vcs_extra+=("${group[@]}") ;;
            __ANALYSIS_SOURCES__)
                vlogan_extra+=("${group[@]}") ;;
            *)
                vcs_extra+=("${group[@]}") ;;
        esac
        i=$((i + 1))
    done
    printf '+ vlogan -full64 -sverilog -kdb -timescale=1ns/1ps %s %s -f %s\n' \
        "${analysis_flags[*]-}" "${ntb_opts[*]-}" "$filelist"
    SYNOPSYS_SIM_SETUP=./synopsys_sim.setup vcs_environment \
        vlogan -full64 -sverilog -kdb -timescale=1ns/1ps \
        ${analysis_flags[@]+"${analysis_flags[@]}"} \
        ${ntb_opts[@]+"${ntb_opts[@]}"} \
        ${vlogan_extra[@]+"${vlogan_extra[@]}"} \
        -f "$filelist"
    printf '+ vcs -full64 -kdb -debug_access+all -timescale=1ns/1ps %s %s %s -o %s\n' \
        "${link_flags[*]-}" "${ntb_opts[*]-}" "$top" "$simv"
    SYNOPSYS_SIM_SETUP=./synopsys_sim.setup vcs_environment \
        vcs -full64 -kdb -debug_access+all -timescale=1ns/1ps \
        ${link_flags[@]+"${link_flags[@]}"} \
        ${ntb_opts[@]+"${ntb_opts[@]}"} \
        "$top" -o "$simv" \
        ${vcs_extra[@]+"${vcs_extra[@]}"}
    exit
fi

echo "VCS-LIB-ERROR: unknown mode $kind" >&2
exit 2
""".replace(
        "__VALUE_FLAGS__",
        "|".join((*VLOGAN_VALUE_FLAGS, *VCS_SHARED_VALUE_FLAGS, *LINK_VALUE_FLAGS)),
    )
    .replace(
        "__SHARED_OPTIONS__",
        "|".join((*VCS_SHARED_VALUE_FLAGS, *(f"{flag}=*" for flag in VCS_SHARED_VALUE_FLAGS))),
    )
    .replace(
        "__ANALYSIS_OPTIONS__",
        "|".join(
            (*VLOGAN_OPTIONS, *VLOGAN_VALUE_FLAGS, *(f"{flag}=*" for flag in VLOGAN_VALUE_FLAGS))
        ),
    )
    .replace("__ANALYSIS_SOURCES__", "|".join(f"*{suffix}" for suffix in VLOGAN_SOURCE_SUFFIXES))
)

LAUNCH_SH = r"""#!/usr/bin/env bash
# generated by solouvm __SOLOUVM_VERSION__ -- do not edit
set -u

run_id=""
detach=0
budget_s=""

while [ $# -gt 0 ]; do
    case "$1" in
        --run-id)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            run_id="$2"; shift 2 ;;
        --budget)
            if [ $# -lt 2 ]; then
                echo "[error] option $1 requires an argument" >&2
                exit 2
            fi
            budget_s="$2"; shift 2 ;;
        --detach)
            detach=1; shift ;;
        --)
            shift
            break ;;
        *)
            echo "[error] unknown option $1" >&2
            exit 2 ;;
    esac
done

if [ -z "$run_id" ]; then
    echo "[error] missing --run-id" >&2
    exit 2
fi
if [ $# -eq 0 ]; then
    echo "[error] missing command after --" >&2
    exit 2
fi

cmd=("$@")

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
case "$script_dir" in
    */.solouvm/gen/bin)
        SOLOUVM_ROOT="$(cd "$script_dir/../../.." && pwd -P)"
        ;;
    *)
        SOLOUVM_ROOT="$(pwd -P)"
        ;;
esac
export SOLOUVM_ROOT

run_dir="$SOLOUVM_ROOT/.solouvm/runs/$run_id"
if ! mkdir -p "$run_dir" 2>/dev/null; then
    echo "[error] cannot create $run_dir" >&2
    exit 2
fi

host=$(hostname -s 2>/dev/null || hostname 2>/dev/null || echo unknown)
pid_file="$run_dir/launch.pid"
done_file="$run_dir/launch.done"
log_file="$run_dir/launch.log"
rm -f "$done_file"

if [ "$detach" -eq 1 ]; then
    if ! : >> "$pid_file" || ! : >> "$log_file"; then
        echo "[error] cannot record background submission in $run_dir" >&2
        exit 2
    fi
    set -m
    nohup bash -c '
        done_f="$1"
        shift
        "$@"
        rc=$?
        : > "$done_f" 2>/dev/null || true
        exit "$rc"
    ' _ "$done_file" "${cmd[@]}" </dev/null >"$log_file" 2>&1 &
    pgid=$!
    set +m
    if ! printf '%s %s\n' "$host" "$pgid" > "$pid_file"; then
        kill -TERM -"$pgid" 2>/dev/null || true
        exit 2
    fi
    if [ -n "$budget_s" ] && LC_ALL=C awk "BEGIN {exit !($budget_s > 0)}"; then
        nohup bash -c '
            sleep "$1"
            pgid="$2"
            rid="$3"
            done_f="$4"
            if [ ! -f "$done_f" ]; then
                if command -v bkill >/dev/null 2>&1; then
                    bkill -J "solouvm_${rid}_*" >/dev/null 2>&1 || true
                fi
                if kill -0 -"$pgid" 2>/dev/null; then
                    kill -TERM -"$pgid" 2>/dev/null || true
                    grace=0
                    while [ "$grace" -lt 10 ] && kill -0 -"$pgid" 2>/dev/null; do
                        sleep 0.5
                        grace=$((grace + 1))
                    done
                    if kill -0 -"$pgid" 2>/dev/null; then
                        kill -KILL -"$pgid" 2>/dev/null || true
                    fi
                fi
                : > "$done_f" 2>/dev/null || true
            fi
        ' _ "$budget_s" "$pgid" "$run_id" "$done_file" </dev/null >/dev/null 2>&1 &
    fi
    exit 0
fi

pgid=""
on_signal() {
    trap '' TERM INT
    if [ -n "${pgid:-}" ]; then
        kill -TERM -"$pgid" 2>/dev/null || true
        wait "$pgid" 2>/dev/null || true
    fi
    : > "$done_file" 2>/dev/null || true
    exit 130
}
trap 'on_signal' TERM INT

set -m
"${cmd[@]}" </dev/null >"$log_file" 2>&1 &
pgid=$!
set +m

printf '%s %s\n' "$host" "$pgid" > "$pid_file"

rc=0
wait "$pgid" || rc=$?
: > "$done_file" 2>/dev/null || true
exit "$rc"
"""


def render_run_job(version: str = __version__) -> str:
    """Render ``run_job.sh`` with ``version`` embedded in the header and ``generator=`` line."""
    check_no_newlines(version, field="version")
    return RUN_JOB_SH.replace("__SOLOUVM_VERSION__", version)


def render_launch(version: str = __version__, *, transport_host: str | None = None) -> str:
    """Render ``launch.sh`` with ``version`` embedded in the header."""
    check_no_newlines(version, field="version")
    script = LAUNCH_SH.replace("__SOLOUVM_VERSION__", version)
    if transport_host:
        check_no_newlines(transport_host, field="transport host")
        shebang, _, body = script.partition("\n")
        return f"{shebang}\n# transport-host: {transport_host}\n{body}"
    return script
