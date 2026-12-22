#!/usr/bin/env bash
# Nested-sampling status line and retry loop; restarts re-clamp ranks to free memory.
# shellcheck source=scripts/lib/rank-budget.sh
. "${BASH_SOURCE[0]%/*}/rank-budget.sh"

# Usage: run_with_progress <output_dir> <max_ndead> <nlive> -- cmd args...
run_with_progress() {
  local output_dir="$1" max_ndead="$2" nlive="$3"
  shift 3
  [ "${1:-}" = "--" ] && shift

  # FIFO keeps tee waitable, so run.log is complete while stdout stays a TTY.
  local log="${output_dir}/run.log" pipe="${output_dir}/.run.log.fifo"
  rm -f "${pipe}"
  mkfifo "${pipe}"
  # Resume appends, preserving the first failure in the log.
  tee -a "${log}" <"${pipe}" &
  local tee_pid=$!
  "$@" >"${pipe}" 2>&1 &
  local pid=$!
  local start
  start="$(date +%s)"

  # Keep watchdog coverage when started under nohup, where no status bar runs.
  local watchdog_pid=""
  if [ "${NS_STALL_TIMEOUT:-0}" -gt 0 ]; then
    _ns_stall_watchdog "${output_dir}" "${NS_STALL_TIMEOUT}" &
    watchdog_pid=$!
    # EXIT covers INT/TERM; SIGKILL is reported by `./ri health`.
    _NS_WATCHDOG_PID="${watchdog_pid}"
    _ns_add_trap '_ns_stop_watchdog' EXIT
  fi

  if [ -t 1 ] && _ns_pin_setup; then
    _ns_add_trap '_ns_pin_teardown' EXIT
    _ns_add_trap '_ns_pin_teardown' INT
    _ns_add_trap '_ns_pin_teardown' TERM
    local drawn
    while kill -0 "${pid}" 2>/dev/null; do
      drawn="$(_ns_now_us)"
      _ns_pin_draw "$(_ns_status_line "${output_dir}" "${max_ndead}" "${nlive}" "${start}")"
      sleep "$(_ns_backoff_interval "${drawn}")"
    done
    _ns_pin_draw "$(_ns_status_line "${output_dir}" "${max_ndead}" "${nlive}" "${start}")"
    _ns_pin_teardown
  elif [ -t 1 ]; then
    # No terminal control: redraw a plain line.
    local drawn
    while kill -0 "${pid}" 2>/dev/null; do
      drawn="$(_ns_now_us)"
      printf '\r%s' "$(_ns_truncate_pad "$(_ns_status_line "${output_dir}" "${max_ndead}" "${nlive}" "${start}")")"
      sleep "$(_ns_backoff_interval "${drawn}")"
    done
    printf '\r%s\n' "$(_ns_truncate_pad "$(_ns_status_line "${output_dir}" "${max_ndead}" "${nlive}" "${start}")")"
  fi

  local status=0
  wait "${pid}" || status=$?
  _ns_stop_watchdog
  if [ -n "${watchdog_pid}" ]; then
    wait "${watchdog_pid}" 2>/dev/null || true
  fi
  # Wait for tee so run.log is complete.
  wait "${tee_pid}" 2>/dev/null || true
  rm -f "${pipe}"
  return "${status}"
}

# Usage: run_with_retries <retries> <output_dir> <max_ndead> <nlive> -- cmd args...
# Recovery retries require progress, reuse sidecars without dead FIFO workers,
# and reset after long attempts. See docs/robustness.md for the contract.
run_with_retries() {
  local retries="$1" output_dir="$2"
  shift
  local reset_after="${NS_RETRY_RESET_SECONDS:-1800}"
  local attempt=0 status=0 before after started ranks arg prev resized
  local log_before=0 from_where
  # Keep arguments mutable so a restart can re-clamp its rank count.
  local -a args=("$@") rescaled
  while :; do
    before="$(_ns_completed_evals "${output_dir}")"
    log_before="$(_ns_log_size "${output_dir}")"
    status=0
    started="$(date +%s)"
    run_with_progress "${args[@]}" || status=$?
    if [ "${status}" -eq 0 ]; then
      # PolyChord's nfail guard ends the search with exit 0 and a normal-looking
      # log(Z); only this line says it never converged (round 337).
      if _ns_attempt_output "${output_dir}" "${log_before}" | grep -q 'unable to proceed after'; then
        _ns_retry_say "${output_dir}" \
          "WARNING: PolyChord stopped early (\"unable to proceed after N: failed spawn" \
          "events\"), so this search did not converge and its log(Z) is not a result." \
          "See docs/robustness.md."
      fi
      return 0
    fi
    after="$(_ns_completed_evals "${output_dir}")"
    # Let the attempt that earned the reset use it.
    if [ "$(($(date +%s) - started))" -ge "${reset_after}" ]; then
      attempt=0
    fi
    if [ "${attempt}" -ge "${retries}" ]; then
      if [ "${retries}" -gt 0 ]; then
        _ns_retry_say "${output_dir}" \
          "not retrying: ${retries} of ${retries} restarts used and this attempt" \
          "(exit ${status}) died inside ${reset_after}s, so the fault is still there." \
          "Why it stopped is above; ./ri resume ${output_dir##*/} tries again anyway."
      fi
      break
    fi
    from_where="PolyChord's checkpoint"
    if [ "${after}" -le "${before}" ]; then
      # Zero progress means a deterministic failure, unless this attempt's
      # output names the checkpoint reader: then quarantine it and retry.
      if _ns_attempt_output "${output_dir}" "${log_before}" \
           | grep -q 'read_write\.F90' \
        && _ns_quarantine_checkpoint "${output_dir}"; then
        from_where="scratch"
        _ns_retry_say "${output_dir}" \
          "the attempt that just failed (exit ${status}) died inside PolyChord's checkpoint" \
          "I/O before scoring anything, so its checkpoint cannot be read: moved aside as" \
          "chains/*.resume.unreadable. Restarting the sampler from scratch, which replays" \
          "the ${after} evaluations already scored from the point cache without imaging."
      else
        _ns_retry_say "${output_dir}" \
          "not retrying: the attempt that just failed (exit ${status}) scored no evaluations," \
          "so another one fails the same way. Why it stopped is above;" \
          "./ri resume ${output_dir##*/} tries again anyway."
        break
      fi
    fi
    # Re-clamp against current memory: another run may have grown since the
    # failed attempt. Down costs time; up risks an OOM score. Never up past
    # what was asked for, so the pools always have a worker per rank.
    ranks="$(_ns_retry_rank_count "${args[@]}")"
    if [ "${ranks}" = "0" ]; then
      _ns_retry_say "${output_dir}" \
        "not retrying: there is no longer memory for even one rank (the FATAL above" \
        "says what is holding it), and a restart that cannot fit scores OOM kills as" \
        "the search's best points. ./ri resume ${output_dir##*/} once there is room."
      break
    fi
    resized=''
    if [ -n "${ranks}" ]; then
      resized=", re-sized to ${ranks} ranks to fit the memory free now"
      rescaled=()
      prev=''
      for arg in "${args[@]}"; do
        case "${prev}" in -np) arg="${ranks}" ;; esac
        case "${arg}" in NS_MPI_PROCS=*) arg="NS_MPI_PROCS=${ranks}" ;; esac
        rescaled+=("${arg}")
        prev="${arg}"
      done
      args=("${rescaled[@]}")
    fi
    # Both hooks are optional for fixtures; log failures, then let the next
    # attempt's progress guard stop if the pool remains unavailable.
    if declare -F sidecar_reset_workers >/dev/null; then
      sidecar_reset_workers 2>&1 | tee -a "${output_dir}/run.log" >&2 || true
    fi
    # Not piped: a pipeline runs it in a subshell, and the pid of the pool it
    # starts must reach this shell's SIDECAR_PIDS, or the exit trap leaves
    # that pool running and the next retry starts a second one beside it. Nor
    # a process substitution, whose pipe the new pool would hold open.
    if declare -F sidecar_restore >/dev/null; then
      sidecar_restore 2>"${output_dir}/.restore.log" || true
      tee -a "${output_dir}/run.log" <"${output_dir}/.restore.log" >&2 || true
      rm -f "${output_dir}/.restore.log"
    fi
    attempt=$((attempt + 1))
    printf '%s exit %s after %s evaluations\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${status}" "${after}" \
      >>"${output_dir}/restarts.log"
    _ns_retry_say "${output_dir}" \
      "attempt failed (exit ${status}) at ${after} evaluations; resuming from ${from_where}" \
      "- retry ${attempt} of ${retries}${resized}. Why it stopped is above."
  done
  return "${status}"
}

# Return a lower rank count, 0 when one rank does not fit, or nothing when the
# command is not an MPI search.
_ns_retry_rank_count() {
  local arg prev='' current='' mb='' label='' ranks
  for arg in "$@"; do
    case "${prev}" in -np) current="${arg}" ;; esac
    case "${arg}" in
      *polychord_r2d2.py) mb="${NS_R2D2_MB}" label=r2d2 ;;
      *polychord_wsclean.py) mb="${NS_WSCLEAN_MB_PER_RANK}" label=wsclean ;;
    esac
    prev="${arg}"
  done
  # Not an MPI search (e.g. self-check fixtures).
  [ -n "${current}" ] && [ -n "${mb}" ] || return 0
  # Fails only when one rank no longer fits.
  ranks="$(ns_budget_ranks "${current}" "${mb}" "${label} restart")" || {
    printf '0\n'
    return 0
  }
  [ "${ranks}" -lt "${current}" ] && printf '%s\n' "${ranks}"
  return 0
}

# Print retry status to stderr and run.log; health reads run.log.
_ns_retry_say() {
  local output_dir="$1"
  shift
  echo "run_with_retries: $*" | tee -a "${output_dir}/run.log" >&2
}

# Evaluations this run has finished, across every attempt. Records
# (eval-*.json, or eval-*/metrics.json from before round 92) rather than
# directories, because a directory without one is an evaluation that was in
# flight when the run died and the next attempt deletes those before it starts
# - so this counts work that survived, and cannot be inflated by the handful
# of directories a crash leaves half-written.
# Records packed into evaluations/records.jsonl (round 93) count too, by name,
# since a packed record may also still be a file, or be packed twice.
_ns_completed_evals() {
  { find "$1/evaluations" -maxdepth 2 \( -name metrics.json -o -name 'eval-*.json' \) 2>/dev/null |
      sed 's#/metrics\.json$##; s#\.json$##; s#.*/##'
    _ns_packed_names "$1/evaluations"
  } | sort -u | wc -l | tr -d ' '
}

# The names in a run's record packs, one a line: `name<TAB>record` lines, in
# records.jsonl and a multi-node run's records.<host>.jsonl (round 290).
_ns_packed_names() {
  local pack
  for pack in "$1"/records.jsonl "$1"/records.*.jsonl; do
    [ -f "${pack}" ] && cut -f1 "${pack}"
  done
  return 0
}

# run.log size, to isolate one attempt's output from earlier ones.
_ns_log_size() {
  [ -f "$1/run.log" ] || { printf '0\n'; return 0; }
  wc -c <"$1/run.log" | tr -d ' '
}

# Usage: _ns_attempt_output <output_dir> <bytes written before the attempt>
_ns_attempt_output() {
  [ -f "$1/run.log" ] || return 0
  tail -c "+$(($2 + 1))" "$1/run.log"
}

_ns_quarantine_checkpoint() {
  local f moved=''
  for f in "$1"/chains/*.resume; do
    [ -f "${f}" ] || continue
    mv -f "${f}" "${f}.unreadable" && moved=1
  done
  [ -n "${moved}" ]
}

# Clear the PID so a later trap cannot signal a reused PID.
_ns_stop_watchdog() {
  [ -n "${_NS_WATCHDOG_PID:-}" ] || return 0
  kill "${_NS_WATCHDOG_PID}" 2>/dev/null || true
  _NS_WATCHDOG_PID=""
}

# Usage: _ns_stall_watchdog <output_dir> <timeout seconds>
#
# Detect hangs that worker timeouts cannot: a stuck rank leaves PolyChord
# waiting forever. Watch completed evaluations, then kill the run by command
# line so retry logic can resume it; mpirun's PID alone is not enough.
# Default timeout is twice IMAGING_REPLY_TIMEOUT, well above the measured
# 23.5s maximum gap; `./ri health` provides the interactive equivalent.
_ns_stall_watchdog() {
  local output_dir="$1" timeout="$2" floor="${NS_STALL_POLL_SECONDS:-60}"
  local last quiet=0 now poll scanned
  poll="${floor}"
  last="$(_ns_completed_evals "${output_dir}")"
  # The sleep outlives a watchdog killed mid-poll, so it must hold none of the
  # run's output: `./ri search | tee` waited up to a poll (60s) for it after
  # the search had finished (round 196). Stdin included, so SC2217 is wrong here.
  # shellcheck disable=SC2217
  while sleep "${poll}" </dev/null >/dev/null 2>&1; do
    scanned="$(_ns_now_us)"
    now="$(_ns_completed_evals "${output_dir}")"
    if [ "${now}" != "${last}" ]; then
      last="${now}"
      quiet=0
    else
      quiet=$((quiet + poll))
      if [ "${quiet}" -ge "${timeout}" ]; then
        _ns_retry_say "${output_dir}" \
          "no evaluation has finished in ${quiet}s (${now} scored, still counting)." \
          "A run that is alive but landing nothing is hung, not slow - killing it" \
          "so it can restart from PolyChord's checkpoint."
        ns_kill_run_ranks "${output_dir}"
        return 0
      fi
    fi
    # The scan is O(evaluations) (~5s at 270k), so back off to bound its cost.
    # The 600s cap keeps reported quiet time within a tenth of the 7200s default.
    poll="$(_ns_backoff_interval "${scanned}" "${floor}" 600)"
  done
}

# Append a trap without replacing sidecar cleanup; run the new command first.
_ns_add_trap() {
  local new="$1" sig="$2" line existing=""
  line="$(trap -p "${sig}")"
  if [ -n "${line}" ]; then
    # Let Bash parse the quoting; stripping text breaks on quotes.
    eval "set -- ${line}"
    existing="$3"
  fi
  # shellcheck disable=SC2064  # expanding now is the point: the trap
  # must carry the commands as they are, not re-read these locals later
  if [ -n "${existing}" ]; then
    trap "${new}; ${existing}" "${sig}"
  else
    trap "${new}" "${sig}"
  fi
}

_ns_pin_active=0

# ponytail: scroll region sized once, not on SIGWINCH; a mid-run resize can
# misplace the reserved line. Trap WINCH if that bites.
_ns_pin_setup() {
  local rows
  rows="$(tput lines 2>/dev/null)" || return 1
  [ -n "${rows}" ] && [ "${rows}" -gt 1 ] || return 1
  printf '\n'
  printf '\e7\e[1;%dr\e8' "$((rows - 1))"
  _ns_pin_active=1
}

_ns_pin_teardown() {
  [ "${_ns_pin_active}" = "1" ] || return 0
  _ns_pin_active=0
  local rows
  rows="$(tput lines 2>/dev/null)" || return 0
  printf '\e[1;%dr' "${rows}"
  printf '\e[%d;1H\e[2K' "${rows}"
}

_ns_pin_draw() {
  local rows
  rows="$(tput lines 2>/dev/null)" || return 0
  printf '\e7\e[%d;1H\e[2K%s\e8' "${rows}" "$(_ns_truncate_pad "$1")"
}

# Clamp to terminal width: a wrapped line lands in the scroll region and
# scrolls away. Pad so a shorter redraw clears the previous tail.
_ns_truncate_pad() {
  local text="$1" cols width
  cols="$(tput cols 2>/dev/null)" || cols=80
  width=$((cols > 1 ? cols - 1 : cols))
  printf '%-*.*s' "${width}" "${width}" "${text}"
}

# Epoch microseconds, or empty on bash < 5 (macOS CI). The separator
# follows the locale.
_ns_now_us() {
  local t="${EPOCHREALTIME:-}"
  printf '%s' "${t/[.,]/}"
}

# Usage: _ns_backoff_interval <_ns_now_us when the poll started> [floor] [cap]
# Sleep 9x the poll's O(evaluations) cost, holding it to ~10% of a core at any
# run size. See docs/nested-sampling-throughput.md.
_ns_backoff_interval() {
  local started="$1" floor="${2:-1}" cap="${3:-30}" now cost
  now="$(_ns_now_us)"
  if [ -z "${started}" ] || [ -z "${now}" ]; then
    echo "${floor}"
    return
  fi
  # Arithmetic, not `[ ] &&`, which returns non-zero under callers' `set -e`.
  cost=$(((now - started) * 9 / 1000000))
  cost=$((cost > cap ? cap : cost))
  echo "$((cost < floor ? floor : cost))"
}

# "<evaluations> <of those, newer than `reference`>".
_ns_count_evals() {
  local dir="$1" reference="${2:-}" total since=0
  # GNU find does both counts in one walk; BSD find (macOS CI) needs two.
  if find "${dir}" -maxdepth 0 -printf '' >/dev/null 2>&1; then
    # One evaluation can be two entries: its record, eval-*.json, and the
    # dir beside it holding what it keeps (round 92). Counted once, by name.
    if [ -n "${reference}" ] && [ -e "${reference}" ]; then
      read -r total since < <(
        find "${dir}" -maxdepth 1 -name 'eval-*' ! -name '*.partial' \
          \( -newer "${reference}" -printf 's %f\n' -o -printf 't %f\n' \) 2>/dev/null |
          { cat; _ns_packed_names "${dir}" | sed 's/^/t /'; } |
          awk '{ n = $2; sub(/\.json$/, "", n)
                 if (!(n in seen)) { seen[n]; total++ }
                 if ($1 == "s" && !(n in new)) { new[n]; since++ } }
               END { print total + 0, since + 0 }'
      )
    else
      total="$({ find "${dir}" -maxdepth 1 -name 'eval-*' ! -name '*.partial' -printf '%f\n' \
        2>/dev/null; _ns_packed_names "${dir}"; } | sed 's/\.json$//' | sort -u | wc -l | tr -d ' ')"
    fi
    echo "${total:-0} ${since:-0}"
    return
  fi
  total="$({ find "${dir}" -maxdepth 1 -name 'eval-*' ! -name '*.partial' 2>/dev/null |
    sed 's#.*/##'; _ns_packed_names "${dir}"; } | sed 's/\.json$//' | sort -u | wc -l | tr -d ' ')"
  if [ -n "${reference}" ] && [ -e "${reference}" ]; then
    since="$(find "${dir}" -maxdepth 1 -name 'eval-*' ! -name '*.partial' -newer "${reference}" \
      2>/dev/null | sed 's/\.json$//' | sort -u | wc -l | tr -d ' ')"
  fi
  echo "${total} ${since}"
}

# Dead points now, not at the last checkpoint (written every nlive, hours
# apart). Evaluations per dead point are near-constant, so evaluations since
# the checkpoint convert to dead points. Same estimate as `./ri health`.
_ns_dead_now() {
  local dead="$1" since="$3" banked=$(($2 - $3))
  if [ "${dead}" -le 0 ] || [ "${banked}" -le 0 ] || [ "${since}" -le 0 ]; then
    echo "${dead}"
    return
  fi
  echo $((dead + (since * dead + banked / 2) / banked))
}

_ns_dead_birth_file() {
  local chains_dir="$1" f
  for f in "${chains_dir}"/*_dead-birth.txt; do
    [ -e "${f}" ] && { echo "${f}"; return; }
  done
}

# Usage: _ns_run_bounded <seconds> <command...>  ->  124 if it did not finish
# `timeout` stand-in: macOS CI lacks it. Signals only the command it started.
_ns_run_bounded() {
  local seconds="$1" pid waited=0
  shift
  "$@" &
  pid=$!
  while kill -0 "${pid}" 2>/dev/null; do
    if [ "${waited}" -ge "${seconds}" ]; then
      kill -9 "${pid}" 2>/dev/null || true
      wait "${pid}" 2>/dev/null || true
      return 124
    fi
    sleep 1
    waited=$((waited + 1))
  done
  wait "${pid}"
}

_ns_count_lines() {
  local file="$1"
  [ -f "${file}" ] || { echo 0; return; }
  wc -l <"${file}" | tr -d ' '
}

# `24s`, `7m36s`, `10h24m`, `2d 6h`. Matches `format_elapsed` in
# scripts/nested-sampling-health.py; `H:MM:SS` read as a timestamp.
_ns_format_elapsed() {
  local s="$1"
  if [ "${s}" -lt 60 ]; then
    printf '%ds' "${s}"
  elif [ "${s}" -lt 3600 ]; then
    printf '%dm%02ds' $((s / 60)) $((s % 60))
  elif [ "${s}" -lt 86400 ]; then
    printf '%dh%02dm' $((s / 3600)) $(((s % 3600) / 60))
  else
    printf '%dd %dh' $((s / 86400)) $(((s % 86400) / 3600))
  fi
}

_ns_render_bar() {
  local pct="$1" width="${2:-30}" filled
  filled=$((pct * width / 100))
  printf '%s%s' "$(printf '%*s' "${filled}" '' | tr ' ' '#')" "$(printf '%*s' $((width - filled)) '')"
}

_ns_status_line() {
  local output_dir="$1" max_ndead="$2" nlive="$3" start="$4"
  local now elapsed dead_file dead_count counts eval_count since dead_now

  now="$(date +%s)"
  elapsed=$((now - start))
  dead_file="$(_ns_dead_birth_file "${output_dir}/chains")"
  dead_count=0
  [ -n "${dead_file}" ] && dead_count="$(_ns_count_lines "${dead_file}")"
  counts="$(_ns_count_evals "${output_dir}/evaluations" "${dead_file}")"
  eval_count="${counts%% *}"
  since="${counts##* }"
  dead_now="$(_ns_dead_now "${dead_count}" "${eval_count}" "${since}")"

  # max_ndead <= 0: PolyChord stops on evidence tolerance; estimate against that.
  if [ "${max_ndead}" -le 0 ]; then
    local total
    # Checkpoint dead count: log(Z) and live points come from that checkpoint.
    if total="$(_ns_evidence_total "${output_dir}/chains" "${dead_count}" "${nlive}")"; then
      _ns_evidence_line "${total}" "${dead_now}" "${eval_count}" "${elapsed}"
    else
      _ns_unbounded_line "${dead_count}" "${eval_count}" "${elapsed}"
    fi
    return
  fi

  local pct eta bar carried=""
  [ "${dead_now}" -ne "${dead_count}" ] && carried="~"
  pct=$((dead_now * 100 / max_ndead))
  [ "${pct}" -gt 100 ] && pct=100

  eta="?"
  if [ "${dead_now}" -gt 0 ] && [ "$((max_ndead - dead_now))" -gt 0 ]; then
    eta="$(_ns_format_elapsed $(((max_ndead - dead_now) * elapsed / dead_now)))"
  elif [ "${dead_now}" -ge "${max_ndead}" ]; then
    eta="0s"
  fi

  bar="$(_ns_render_bar "${pct}" 30)"

  # The operator's cap stays plain; carried figures get `~`.
  printf '[%s] %s%3d%%  %s%d/%d dead points (%d evaluations)  elapsed %s  eta %s%s' \
    "${bar}" "${carried}" "${pct}" "${carried}" "${dead_now}" "${max_ndead}" \
    "${eval_count}" "$(_ns_format_elapsed "${elapsed}")" "${carried}" "${eta}"
}

# Bouncing block so a no-budget run visibly ticks, until _ns_evidence_total
# has the chains files it needs.
_ns_unbounded_line() {
  local dead_count="$1" eval_count="$2" elapsed="$3"
  local bar_width=30 period pos i
  period=$((2 * (bar_width - 1)))
  pos=$((elapsed % period))
  [ "${pos}" -ge "${bar_width}" ] && pos=$((period - pos))

  local bar=""
  for ((i = 0; i < bar_width; i++)); do
    bar+=$([ "${i}" -eq "${pos}" ] && echo "#" || echo " ")
  done

  local rate="-"
  [ "${elapsed}" -gt 0 ] && rate="$((dead_count * 60 / elapsed))/min"

  printf '[%s] %d dead points (%d evaluations)  rate %s  elapsed %s  (no --max-ndead cap, stopping on evidence tolerance)' \
    "${bar}" "${dead_count}" "${eval_count}" "${rate}" "$(_ns_format_elapsed "${elapsed}")"
}

# Every figure carries `~`: the total is estimated, not the operator's cap.
_ns_evidence_line() {
  local total="$1" dead_now="$2" eval_count="$3" elapsed="$4"
  local bar eta="?" pct
  pct=$((dead_now * 100 / total))
  [ "${pct}" -gt 100 ] && pct=100
  bar="$(_ns_render_bar "${pct}" 30)"
  local note="(evidence tolerance, no --max-ndead cap)"
  if [ "$((total - dead_now))" -gt 0 ] && [ "${dead_now}" -gt 0 ]; then
    eta="$(_ns_format_elapsed $(((total - dead_now) * elapsed / dead_now)))"
  elif [ "${dead_now}" -ge "${total}" ]; then
    # Not "eta 0s": the total is as stale as the checkpoint, so passing it
    # means the estimate is out of date, not that the run is done.
    note="(past the ~${total} estimate; the next checkpoint revises it)"
  fi
  printf '[%s] ~%3d%%  ~%d/~%d dead points (%d evaluations)  elapsed %s  eta ~%s  %s' \
    "${bar}" "${pct}" "${dead_now}" "${total}" "${eval_count}" \
    "$(_ns_format_elapsed "${elapsed}")" "${eta}" "${note}"
}

# Measured stopping fraction of banked evidence (PolyChord's 1e-3 default
# under-predicts). See docs/run-health.md. Must match TERMINATION_EVIDENCE_RATIO
# in scripts/nested-sampling-health.py; self_check enforces it.
_NS_TERMINATION_EVIDENCE_RATIO=1.2e-4

_ns_stats_file() {
  local chains_dir="$1" f
  for f in "${chains_dir}"/*.stats; do
    [ -e "${f}" ] && { echo "${f}"; return; }
  done
}

_ns_phys_live_file() {
  local chains_dir="$1" f
  for f in "${chains_dir}"/*_phys_live.txt; do
    [ -e "${f}" ] && { echo "${f}"; return; }
  done
}

# Total dead points an uncapped run will take, from chains/*.stats log(Z) and
# chains/*_phys_live.txt loglikes. Approximates PolyChord's per-cluster logXp
# as -ndead/nlive, so multi-cluster runs diverge more.
# Returns a count, not a ratio: the ratio falls exponentially, a count is linear.
_ns_evidence_total() {
  local chains_dir="$1" dead_count="$2" nlive="$3"
  local stats_file live_file logz
  [ "${dead_count}" -gt 0 ] && [ "${nlive}" -gt 0 ] || return 1
  # Inside the first e-fold the estimate is just its own constant.
  [ "${dead_count}" -ge "${nlive}" ] || return 1
  stats_file="$(_ns_stats_file "${chains_dir}")"
  live_file="$(_ns_phys_live_file "${chains_dir}")"
  [ -n "${stats_file}" ] && [ -n "${live_file}" ] || return 1
  logz="$(grep -m1 '^log(Z)' "${stats_file}" 2>/dev/null | awk '{print $3}')"
  [ -n "${logz}" ] || return 1
  awk -v logz="${logz}" -v ndead="${dead_count}" -v nlive="${nlive}" \
      -v ratio="${_NS_TERMINATION_EVIDENCE_RATIO}" '
    { n++; ll[n] = $NF }
    END {
      if (n == 0) exit 1
      max = ll[1]
      for (i = 2; i <= n; i++) if (ll[i] > max) max = ll[i]
      s = 0
      for (i = 1; i <= n; i++) s += exp(ll[i] - max)
      live_logz = (max + log(s)) - log(n) + (-ndead / nlive)
      remaining = nlive * (live_logz - logz - log(ratio))
      if (remaining < 0) remaining = 0
      printf "%d", ndead + int(remaining + 0.5)
    }
  ' "${live_file}"
}

self_check() {
  local tmp health_report
  tmp="$(mktemp -d)"
  mkdir "${tmp}/chains" "${tmp}/evaluations"

  [ "$(_ns_dead_birth_file "${tmp}/chains")" = "" ] || { echo "FAIL: no dead-birth file yet"; exit 1; }
  [ "$(_ns_count_lines "${tmp}/chains/missing")" = "0" ] || { echo "FAIL: missing file counts as 0"; exit 1; }

  printf 'l1\nl2\nl3\n' >"${tmp}/chains/wsclean_vlaa_dead-birth.txt"
  [ "$(_ns_dead_birth_file "${tmp}/chains")" = "${tmp}/chains/wsclean_vlaa_dead-birth.txt" ] || {
    echo "FAIL: dead-birth file not found"; exit 1
  }
  [ "$(_ns_count_lines "${tmp}/chains/wsclean_vlaa_dead-birth.txt")" = "3" ] || { echo "FAIL: dead-birth line count"; exit 1; }

  # Both layouts (round 92): eval-0003-c is a record with the dir it keeps
  # beside it, eval-0004-d a record alone, and a .partial is not a record.
  mkdir "${tmp}/evaluations/eval-0001-a" "${tmp}/evaluations/eval-0002-b" \
    "${tmp}/evaluations/eval-0003-c"
  echo '{}' >"${tmp}/evaluations/eval-0003-c.json"
  echo '{}' >"${tmp}/evaluations/eval-0004-d.json"
  echo '{' >"${tmp}/evaluations/eval-0005-e.json.partial"
  local dead_file="${tmp}/chains/wsclean_vlaa_dead-birth.txt"
  [ "$(_ns_count_evals "${tmp}/evaluations")" = "4 0" ] || {
    echo "FAIL: evaluations count: $(_ns_count_evals "${tmp}/evaluations")"; exit 1
  }
  # -t rather than -d: the timestamp form is POSIX and BSD touch has no -d.
  touch -t 202601010000 "${tmp}/evaluations"/eval-*
  touch -t 202601010100 "${dead_file}"
  touch -t 202601010200 "${tmp}/evaluations/eval-0003-c" "${tmp}/evaluations/eval-0003-c.json" \
    "${tmp}/evaluations/eval-0004-d.json"
  [ "$(_ns_count_evals "${tmp}/evaluations" "${dead_file}")" = "4 2" ] || {
    echo "FAIL: split either side of the checkpoint: $(_ns_count_evals "${tmp}/evaluations" "${dead_file}")"
    exit 1
  }
  [ "$(_ns_count_evals "${tmp}/evaluations" "${tmp}/chains/absent")" = "4 0" ] || {
    echo "FAIL: missing reference must not split"; exit 1
  }
  # Packed records (round 93) count once by name, before the checkpoint: one
  # still a file too (eval-0004-d), one packed only (eval-0006-f).
  # And a multi-node run's node pack (round 290) as one with them.
  printf 'eval-0004-d\t{}\n' >"${tmp}/evaluations/records.jsonl"
  printf 'eval-0006-f\t{}\n' >"${tmp}/evaluations/records.node-b.jsonl"
  [ "$(_ns_count_evals "${tmp}/evaluations" "${dead_file}")" = "5 2" ] || {
    echo "FAIL: packed records: $(_ns_count_evals "${tmp}/evaluations" "${dead_file}")"; exit 1
  }
  [ "$(_ns_count_evals "${tmp}/evaluations")" = "5 0" ] || {
    echo "FAIL: packed records, no reference: $(_ns_count_evals "${tmp}/evaluations")"; exit 1
  }
  [ "$(_ns_completed_evals "${tmp}")" = "3" ] || {
    echo "FAIL: completed with packed records: $(_ns_completed_evals "${tmp}")"; exit 1
  }
  rm "${tmp}/evaluations/records.jsonl" "${tmp}/evaluations/records.node-b.jsonl"

  # Back-off scales with draw cost; no clock keeps the floor.
  local now_us
  now_us="$(_ns_now_us)"
  if [ -n "${now_us}" ]; then
    [ "$(_ns_backoff_interval "$((now_us - 40000))")" = "1" ] || {
      echo "FAIL: a 40ms draw must keep the one-second cadence"; exit 1
    }
    [ "$(_ns_backoff_interval "$((now_us - 720000))")" = "6" ] || {
      echo "FAIL: a 720ms draw must back off: $(_ns_backoff_interval "$((now_us - 720000))")"; exit 1
    }
    [ "$(_ns_backoff_interval "$((now_us - 60000000))")" = "30" ] || {
      echo "FAIL: the back-off must be capped"; exit 1
    }
    # Watchdog: same back-off with its own floor and cap.
    [ "$(_ns_backoff_interval "$((now_us - 200000))" 60 600)" = "60" ] || {
      echo "FAIL: a cheap scan must keep the watchdog's poll floor"; exit 1
    }
    [ "$(_ns_backoff_interval "$((now_us - 20000000))" 60 600)" = "180" ] || {
      echo "FAIL: an expensive scan must back the watchdog off: $(_ns_backoff_interval "$((now_us - 20000000))" 60 600)"
      exit 1
    }
    [ "$(_ns_backoff_interval "$((now_us - 600000000))" 60 600)" = "600" ] || {
      echo "FAIL: the watchdog's back-off must be capped"; exit 1
    }
  fi
  [ "$(_ns_backoff_interval "")" = "1" ] || { echo "FAIL: no clock means no back-off"; exit 1; }
  [ "$(_ns_backoff_interval "" 60 600)" = "60" ] || {
    echo "FAIL: no clock means the caller's floor"; exit 1
  }

  [ "$(_ns_dead_now 100 1000 100)" = "111" ] || { echo "FAIL: dead_now: $(_ns_dead_now 100 1000 100)"; exit 1; }
  [ "$(_ns_dead_now 10 100 5)" = "11" ] || { echo "FAIL: dead_now rounds up"; exit 1; }
  [ "$(_ns_dead_now 10 100 4)" = "10" ] || { echo "FAIL: dead_now rounds down"; exit 1; }
  [ "$(_ns_dead_now 0 1000 100)" = "0" ] || { echo "FAIL: dead_now with no dead points"; exit 1; }
  [ "$(_ns_dead_now 100 1000 0)" = "100" ] || { echo "FAIL: dead_now on a fresh checkpoint"; exit 1; }
  [ "$(_ns_dead_now 100 100 100)" = "100" ] || { echo "FAIL: dead_now with nothing banked"; exit 1; }

  [ "$(_ns_format_elapsed 3661)" = "1h01m" ] || { echo "FAIL: format_elapsed"; exit 1; }
  [ "$(_ns_format_elapsed 59)" = "59s" ] || { echo "FAIL: format_elapsed short"; exit 1; }
  [ "$(_ns_format_elapsed 65)" = "1m05s" ] || { echo "FAIL: format_elapsed minutes"; exit 1; }
  [ "$(_ns_format_elapsed 3599)" = "59m59s" ] || { echo "FAIL: format_elapsed hour boundary"; exit 1; }
  [ "$(_ns_format_elapsed 194400)" = "2d 6h" ] || { echo "FAIL: format_elapsed days"; exit 1; }

  local long_line padded
  long_line="$(printf 'x%.0s' $(seq 1 200))"
  padded="$(_ns_truncate_pad "${long_line}")"
  [ "${#padded}" = "79" ] || { echo "FAIL: long line not clamped to 79 cols: ${#padded}"; exit 1; }
  padded="$(_ns_truncate_pad "short")"
  [ "${#padded}" = "79" ] || { echo "FAIL: short line not padded to 79 cols: ${#padded}"; exit 1; }
  case "${padded}" in
    "short"*) ;;
    *) echo "FAIL: padding altered the content: ${padded}"; exit 1 ;;
  esac

  # Dead points, not evaluations, drive the percent. Two of four evaluations
  # are after the checkpoint, so 3 dead points carry to ~6; the cap stays plain.
  local line
  line="$(_ns_status_line "${tmp}" 12 8 "$(($(date +%s) - 60))")"
  case "${line}" in
    *"~ 50%  ~6/12 dead points (4 evaluations)"*) ;;
    *) echo "FAIL: status line dead/eval split: ${line}"; exit 1 ;;
  esac
  # Nothing to carry: exact count, no `~`.
  touch "${dead_file}"
  line="$(_ns_status_line "${tmp}" 12 8 "$(($(date +%s) - 60))")"
  case "${line}" in
    *" 25%  3/12 dead points (4 evaluations)"*) ;;
    *) echo "FAIL: fresh checkpoint must not be marked estimated: ${line}"; exit 1 ;;
  esac

  # Uncapped, before chains/*.stats exists: a rate, no ETA or percent.
  line="$(_ns_status_line "${tmp}" -1 8 "$(($(date +%s) - 90))")"
  case "${line}" in
    *eta*) echo "FAIL: unbounded max_ndead printed an eta: ${line}"; exit 1 ;;
  esac
  case "${line}" in
    *%*) echo "FAIL: unbounded max_ndead printed a percent: ${line}"; exit 1 ;;
  esac
  case "${line}" in
    *"2/min"*) ;;
    *) echo "FAIL: unbounded max_ndead did not show a rate: ${line}"; exit 1 ;;
  esac

  # The bounce sweeps end to end and back.
  _ns_bar_pos() {
    local bar="${1#*[}" i=0
    bar="${bar%%]*}"
    while [ "${i}" -lt "${#bar}" ]; do
      [ "${bar:${i}:1}" = "#" ] && { echo "${i}"; return; }
      i=$((i + 1))
    done
    echo "-1"
  }
  [ "$(_ns_bar_pos "$(_ns_unbounded_line 0 0 0)")" = "0" ] || { echo "FAIL: bounce at t=0"; exit 1; }
  [ "$(_ns_bar_pos "$(_ns_unbounded_line 0 0 29)")" = "29" ] || { echo "FAIL: bounce at t=29 (far end)"; exit 1; }
  [ "$(_ns_bar_pos "$(_ns_unbounded_line 0 0 30)")" = "28" ] || { echo "FAIL: bounce at t=30 (reversed)"; exit 1; }
  [ "$(_ns_bar_pos "$(_ns_unbounded_line 0 0 58)")" = "0" ] || { echo "FAIL: bounce at t=58 (full period)"; exit 1; }

  # With chains files, uncapped switches to an estimate. nlive=2, ndead=10,
  # loglikes 0, log(Z)=0: live_logZ = -5, 4.03 nats to ln(1.2e-4), so 8 more = 18.
  printf 'log(Z)       =   0.0 +/-   0.1\n' >"${tmp}/chains/wsclean_vlaa.stats"
  printf '0.1 0.2 0.0\n0.3 0.4 0.0\n' >"${tmp}/chains/wsclean_vlaa_phys_live.txt"
  [ "$(_ns_evidence_total "${tmp}/chains" 10 2)" = "18" ] || {
    echo "FAIL: evidence total: $(_ns_evidence_total "${tmp}/chains" 10 2)"; exit 1
  }
  # 10 dead points, nothing carried: 10/18 = 55%, 8 left at 10/60s = 48s eta.
  seq 1 10 >"${dead_file}"
  line="$(_ns_status_line "${tmp}" -1 2 "$(($(date +%s) - 60))")"
  case "${line}" in
    *"~ 55%"*"~10/~18 dead points"*"eta ~48s"*"evidence tolerance"*) ;;
    *) echo "FAIL: status line did not switch to the evidence total: ${line}"; exit 1 ;;
  esac
  # Carried to 20, past the 18 estimate: percent clamps at 100 and the eta is
  # not 0s, because a stale estimate was overtaken, not the run finished.
  touch -t 202601010100 "${dead_file}"
  touch -t 202601010200 "${tmp}/evaluations/eval-0003-c" "${tmp}/evaluations/eval-0003-c.json" \
    "${tmp}/evaluations/eval-0004-d.json"
  line="$(_ns_status_line "${tmp}" -1 2 "$(($(date +%s) - 60))")"
  case "${line}" in
    *"~100%"*"~20/~18 dead points"*"eta ~?"*"past the ~18 estimate; the next checkpoint revises it"*) ;;
    *) echo "FAIL: carried count past the estimated total: ${line}"; exit 1 ;;
  esac
  case "${line}" in
    *"eta ~0s"*|*"evidence tolerance"*)
      echo "FAIL: past the estimate still claims it is done: ${line}"; exit 1 ;;
  esac
  touch "${dead_file}"
  # No dead points: fall back to the bounce.
  _ns_evidence_total "${tmp}/chains" 0 2 >/dev/null && { echo "FAIL: evidence total with 0 dead points should fail"; exit 1; }
  # Nor inside the first e-fold.
  _ns_evidence_total "${tmp}/chains" 1 2 >/dev/null && { echo "FAIL: evidence total inside the first e-fold should fail"; exit 1; }
  # Past the stopping ratio (live_logZ -10 < -9.03): total never drops below ndead.
  [ "$(_ns_evidence_total "${tmp}/chains" 20 2)" = "20" ] || {
    echo "FAIL: past the stopping ratio: $(_ns_evidence_total "${tmp}/chains" 20 2)"; exit 1
  }

  # The bar and `./ri health` must share the stopping fraction.
  health_report="${BASH_SOURCE[0]%/*}/../nested-sampling-health.py"
  if [ -f "${health_report}" ]; then
    grep -q "^TERMINATION_EVIDENCE_RATIO = ${_NS_TERMINATION_EVIDENCE_RATIO}\$" \
      "${health_report}" || {
      echo "FAIL: ${health_report} no longer carries TERMINATION_EVIDENCE_RATIO = ${_NS_TERMINATION_EVIDENCE_RATIO}"
      exit 1
    }
  fi

  # _ns_add_trap must append to an existing trap, not replace it - a naive
  # `trap ... EXIT` here would silently disable start-sidecars.sh's pool
  # cleanup on exit/Ctrl-C.
  (
    log="${tmp}/trap.log"
    # shellcheck disable=SC2064  # ${log} must expand before the subshell exits
    trap "echo existing >>'${log}'" EXIT
    _ns_add_trap "echo new >>'${log}'" EXIT
  )
  [ "$(cat "${tmp}/trap.log")" = "$(printf 'new\nexisting')" ] || {
    echo "FAIL: trap chaining order/content: $(cat "${tmp}/trap.log")"; exit 1
  }

  # Output is logged and the exit status survives (run scripts are `set -e`).
  local run_dir="${tmp}/run"
  mkdir -p "${run_dir}"
  local status=0
  run_with_progress "${run_dir}" -1 2 -- \
    sh -c 'echo to-stdout; echo to-stderr >&2; exit 7' >"${tmp}/terminal" 2>&1 || status=$?
  [ "${status}" = "7" ] || { echo "FAIL: exit status ${status}, want 7"; exit 1; }
  grep -q '^to-stdout$' "${run_dir}/run.log" || { echo "FAIL: stdout not logged"; exit 1; }
  grep -q '^to-stderr$' "${run_dir}/run.log" || { echo "FAIL: stderr not logged"; exit 1; }
  grep -q '^to-stdout$' "${tmp}/terminal" || { echo "FAIL: stdout not passed through"; exit 1; }
  # Appended across runs: the first failure is usually the one worth reading.
  run_with_progress "${run_dir}" -1 2 -- sh -c 'echo second-run' >/dev/null 2>&1
  grep -q '^to-stdout$' "${run_dir}/run.log" || { echo "FAIL: log truncated on resume"; exit 1; }
  grep -q '^second-run$' "${run_dir}/run.log" || { echo "FAIL: second run not logged"; exit 1; }
  # Last line kept; sized past the pipe buffer.
  # shellcheck disable=SC2016  # $i is sh's, not ours
  run_with_progress "${run_dir}" -1 2 -- \
    sh -c 'i=0; while [ $i -lt 20000 ]; do echo "line-$i"; i=$((i + 1)); done; exit 3' \
    >/dev/null 2>&1
  [ "$(tail -n 1 "${run_dir}/run.log")" = "line-19999" ] || {
    echo "FAIL: last line lost: $(tail -n 1 "${run_dir}/run.log")"; exit 1
  }
  [ ! -e "${run_dir}/.run.log.fifo" ] || { echo "FAIL: fifo left behind"; exit 1; }
  # A piped run ends with its command, not with the watchdog's orphaned
  # sleep, which used to hold the pipe open for the rest of a poll (round 196).
  local piped_start
  piped_start="$(date +%s)"
  NS_STALL_TIMEOUT=600 NS_STALL_POLL_SECONDS=30 \
    run_with_progress "${run_dir}" -1 2 -- sleep 2 2>&1 | cat >/dev/null
  [ $(($(date +%s) - piped_start)) -lt 15 ] \
    || { echo "FAIL: a piped run waited on the stall watchdog's sleep"; exit 1; }

  # run_with_retries: progress earns a retry. No dead points on purpose: a run
  # killed inside the checkpoint interval after real work still made progress.
  local retry_dir="${tmp}/retry"
  mkdir -p "${retry_dir}/chains"
  # $0 is the child `sh`'s directory argument.
  # shellcheck disable=SC2016
  local progressing='n=$(ls "$0"/evaluations 2>/dev/null | wc -l | tr -d " ");
    mkdir -p "$0"/evaluations/eval-$n; echo {} >"$0"/evaluations/eval-$n/metrics.json;
    echo a >>"$0"/attempts; exit 5'
  status=0
  run_with_retries 2 "${retry_dir}" -1 2 -- sh -c "${progressing}" "${retry_dir}" \
    >/dev/null 2>&1 || status=$?
  [ "${status}" = "5" ] || { echo "FAIL: retried exit status ${status}, want 5"; exit 1; }
  [ "$(_ns_count_lines "${retry_dir}/attempts")" = "3" ] || {
    echo "FAIL: attempts $(_ns_count_lines "${retry_dir}/attempts"), want 1 + 2 retries"; exit 1
  }
  # ./ri health counts restarts from this file.
  [ "$(_ns_count_lines "${retry_dir}/restarts.log")" = "2" ] || {
    echo "FAIL: restarts.log has $(_ns_count_lines "${retry_dir}/restarts.log") lines, want 2"
    exit 1
  }

  # Every retry gives the worker pools a chance to come back first. A pool
  # that died takes every later attempt with it - the rank finds no worker
  # instantly and the no-progress guard above then calls the run
  # deterministic - so the hook has to fire once per retry, not once per run.
  # Called by name because start-sidecars.sh is sourced by the run scripts and
  # not by this file, which keeps the retry loop runnable without apptainer.
  local hook_dir="${tmp}/hook"
  mkdir -p "${hook_dir}/chains"
  _restored_here=0
  sidecar_restore() { echo r >>"${hook_dir}/restores"; _restored_here=$((_restored_here + 1)); }
  run_with_retries 2 "${hook_dir}" -1 2 -- sh -c "${progressing}" "${hook_dir}" \
    >/dev/null 2>&1 || true
  unset -f sidecar_restore
  [ "$(_ns_count_lines "${hook_dir}/restores")" = "2" ] || {
    echo "FAIL: sidecar_restore called $(_ns_count_lines "${hook_dir}/restores") times, want 2"
    exit 1
  }
  # In this shell, not a subshell: the real hook records the pool it starts.
  [ "${_restored_here}" = "2" ] || {
    echo "FAIL: sidecar_restore ran in a subshell; the pools it starts would leak"
    exit 1
  }

  # Scoring nothing is deterministic: one attempt. A dir without metrics.json
  # is not work.
  local stuck_dir="${tmp}/stuck"
  mkdir -p "${stuck_dir}/chains"
  status=0
  # shellcheck disable=SC2016
  run_with_retries 2 "${stuck_dir}" -1 2 -- \
    sh -c 'mkdir -p "$0"/evaluations/eval-in-flight; echo a >>"$0"/attempts; exit 5' \
    "${stuck_dir}" >/dev/null 2>&1 || status=$?
  [ "${status}" = "5" ] || { echo "FAIL: stuck exit status ${status}, want 5"; exit 1; }
  [ "$(_ns_count_lines "${stuck_dir}/attempts")" = "1" ] || {
    echo "FAIL: no-progress failure retried $(_ns_count_lines "${stuck_dir}/attempts") times"; exit 1
  }
  [ ! -e "${stuck_dir}/restarts.log" ] || { echo "FAIL: restart logged without a retry"; exit 1; }

  # A truncated checkpoint fails every resume in Fortran before scoring: move
  # it aside and retry. The fixture prints the real gfortran error.
  local torn_dir="${tmp}/torn"
  mkdir -p "${torn_dir}/chains"
  echo truncated >"${torn_dir}/chains/r.resume"
  status=0
  # shellcheck disable=SC2016
  run_with_retries 2 "${torn_dir}" -1 2 -- sh -c '
    echo a >>"$0"/attempts
    [ -f "$0"/chains/r.resume ] || exit 0
    echo "At line 354 of file read_write.F90 (unit = 10, file = '\''$0/chains/r.resume'\'')"
    echo "Fortran runtime error: End of file"
    exit 2' "${torn_dir}" >/dev/null 2>&1 || status=$?
  [ "${status}" = "0" ] || { echo "FAIL: torn checkpoint exit ${status}, want 0"; exit 1; }
  [ "$(_ns_count_lines "${torn_dir}/attempts")" = "2" ] || {
    echo "FAIL: torn checkpoint attempts $(_ns_count_lines "${torn_dir}/attempts"), want 2"; exit 1
  }
  [ -f "${torn_dir}/chains/r.resume.unreadable" ] || {
    echo "FAIL: torn checkpoint not kept as evidence"; exit 1
  }
  [ ! -e "${torn_dir}/chains/r.resume" ] || {
    echo "FAIL: torn checkpoint left in place, so the restart reads it again"; exit 1
  }
  # Counted as a restart like any other.
  [ "$(_ns_count_lines "${torn_dir}/restarts.log")" = "1" ] || {
    echo "FAIL: checkpoint recovery left no restart line"; exit 1
  }

  # Repeated tears (full disk) are bounded by the retry budget, not capped at one.
  local torn_again_dir="${tmp}/torn-again"
  mkdir -p "${torn_again_dir}/chains"
  echo truncated >"${torn_again_dir}/chains/r.resume"
  # shellcheck disable=SC2016
  run_with_retries 2 "${torn_again_dir}" -1 2 -- sh -c '
    echo a >>"$0"/attempts; echo truncated >"$0"/chains/r.resume
    echo "At line 354 of file read_write.F90"; exit 2' \
    "${torn_again_dir}" >/dev/null 2>&1 || true
  [ "$(_ns_count_lines "${torn_again_dir}/attempts")" = "3" ] || {
    echo "FAIL: repeated checkpoint tear ran $(_ns_count_lines "${torn_again_dir}/attempts")" \
      "attempts, want 1 + 2 retries"; exit 1
  }

  # Only on that evidence: other no-progress failures keep a good checkpoint.
  local intact_dir="${tmp}/intact"
  mkdir -p "${intact_dir}/chains"
  echo fine >"${intact_dir}/chains/r.resume"
  # shellcheck disable=SC2016
  run_with_retries 2 "${intact_dir}" -1 2 -- \
    sh -c 'echo a >>"$0"/attempts; echo "FATAL: no such SIF" >&2; exit 5' \
    "${intact_dir}" >/dev/null 2>&1 || true
  [ "$(_ns_count_lines "${intact_dir}/attempts")" = "1" ] || {
    echo "FAIL: unrelated failure retried $(_ns_count_lines "${intact_dir}/attempts") times"; exit 1
  }
  [ "$(cat "${intact_dir}/chains/r.resume")" = "fine" ] || {
    echo "FAIL: good checkpoint moved aside for an unrelated failure"; exit 1
  }

  # Evidence must come from the failing attempt, not anywhere in the appended
  # run.log: attempt 1 hits the error, attempt 2 fails for another reason.
  local stale_dir="${tmp}/stale"
  mkdir -p "${stale_dir}/chains"
  echo fine >"${stale_dir}/chains/r.resume"
  # shellcheck disable=SC2016
  run_with_retries 2 "${stale_dir}" -1 2 -- sh -c '
    if [ ! -f "$0"/attempts ]; then
      mkdir -p "$0"/evaluations/eval-0; echo {} >"$0"/evaluations/eval-0/metrics.json
      echo "At line 354 of file read_write.F90 (unit = 10, file = r.resume)"
    fi
    echo a >>"$0"/attempts; exit 5' "${stale_dir}" >/dev/null 2>&1 || true
  [ "$(cat "${stale_dir}/chains/r.resume")" = "fine" ] || {
    echo "FAIL: an earlier attempt's checkpoint error condemned a later good one"; exit 1
  }

  # Banked dead points still earn a retry.
  local banked_dir="${tmp}/banked"
  mkdir -p "${banked_dir}/chains"
  echo x >"${banked_dir}/chains/r_dead-birth.txt"
  status=0
  run_with_retries 1 "${banked_dir}" -1 2 -- sh -c "${progressing}" "${banked_dir}" \
    >/dev/null 2>&1 || status=$?
  [ "$(_ns_count_lines "${banked_dir}/attempts")" = "2" ] || {
    echo "FAIL: run with dead points retried $(_ns_count_lines "${banked_dir}/attempts") times"
    exit 1
  }

  # A restart re-sizes itself against the memory free now. The rank count in
  # the command is `ns_budget_ranks`' answer from when the run started, and
  # the host it fitted then is several sessions' host now - so a restart that
  # replays it lands in the OOM killer, which PolyChord scores as the best
  # points of the search rather than as a failure.
  #
  # The fixture is the `progressing` command with an mpirun-shaped tail, and
  # it writes back the arguments it was actually called with: that is the only
  # place the rewrite is observable. The reservation directory is private
  # because `ns_budget_ranks` reaps leaked pools and writes a real
  # reservation - neither belongs in a self-check on a host other sessions
  # are running searches on.
  local resize_dir="${tmp}/resize"
  mkdir -p "${resize_dir}/chains"
  # shellcheck disable=SC2016  # $0 and $* are the child `sh`'s, not ours
  local recording='n=$(ls "$0"/evaluations 2>/dev/null | wc -l | tr -d " ");
    mkdir -p "$0"/evaluations/eval-$n; echo {} >"$0"/evaluations/eval-$n/metrics.json;
    echo "$*" >>"$0"/attempts; exit 5'
  status=0
  # 4096MB of headroom, R2D2's shared memory and two of its ranks, against a
  # command asking for 8.
  # shellcheck disable=SC2030,SC2031  # the subshell is the point: each case
  # gets its own budget dir and free-memory reading and leaks neither
  (
    export NS_RANK_BUDGET_DIR="${tmp}/budget"
    export NS_AVAILABLE_MB=$((4096 + NS_R2D2_SHARED_MB + 2 * NS_R2D2_MB_PER_RANK))
    run_with_retries 1 "${resize_dir}" -1 2 -- sh -c "${recording}" "${resize_dir}" \
      -e NS_MPI_PROCS=8 -np 8 python3 /opt/ri-nested-sampling/polychord_r2d2.py
  ) >/dev/null 2>&1 || status=$?
  [ "${status}" = "5" ] || { echo "FAIL: re-sized retry exit ${status}, want 5"; exit 1; }
  # Only the restart is re-sized.
  case "$(sed -n 1p "${resize_dir}/attempts")" in
    *"NS_MPI_PROCS=8"*"-np 8 "*) ;;
    *) echo "FAIL: first attempt rewritten: $(sed -n 1p "${resize_dir}/attempts")"; exit 1 ;;
  esac
  # Both spellings: ranks read NS_MPI_PROCS, mpirun reads -np.
  case "$(sed -n 2p "${resize_dir}/attempts")" in
    *"NS_MPI_PROCS=2"*"-np 2 "*) ;;
    *) echo "FAIL: restart not re-sized: $(sed -n 2p "${resize_dir}/attempts")"; exit 1 ;;
  esac

  # No room for one rank: stop, and say why.
  local starved_dir="${tmp}/starved"
  mkdir -p "${starved_dir}/chains"
  status=0
  # shellcheck disable=SC2030,SC2031  # the subshell is the point: each case
  # gets its own budget dir and free-memory reading and leaks neither
  (
    export NS_RANK_BUDGET_DIR="${tmp}/budget"
    export NS_AVAILABLE_MB=$((4096 + 100))
    run_with_retries 1 "${starved_dir}" -1 2 -- sh -c "${recording}" "${starved_dir}" \
      -e NS_MPI_PROCS=8 -np 8 python3 /opt/ri-nested-sampling/polychord_r2d2.py
  ) >/dev/null 2>&1 || status=$?
  [ "${status}" = "5" ] || { echo "FAIL: starved retry exit ${status}, want 5"; exit 1; }
  [ "$(_ns_count_lines "${starved_dir}/attempts")" = "1" ] || {
    echo "FAIL: retried with no memory for a rank"; exit 1
  }
  [ ! -e "${starved_dir}/restarts.log" ] || {
    echo "FAIL: restart logged for a retry that never ran"; exit 1
  }
  grep -q "memory for even one rank" "${starved_dir}/run.log" || {
    echo "FAIL: run.log does not say why the restart was refused"; exit 1
  }

  # With room, the command is unchanged.
  local roomy_dir="${tmp}/roomy"
  mkdir -p "${roomy_dir}/chains"
  status=0
  # shellcheck disable=SC2030,SC2031  # the subshell is the point: each case
  # gets its own budget dir and free-memory reading and leaks neither
  (
    export NS_RANK_BUDGET_DIR="${tmp}/budget"
    export NS_AVAILABLE_MB=$((4096 + 64 * 3500))
    run_with_retries 1 "${roomy_dir}" -1 2 -- sh -c "${recording}" "${roomy_dir}" \
      -e NS_MPI_PROCS=8 -np 8 python3 /opt/ri-nested-sampling/polychord_r2d2.py
  ) >/dev/null 2>&1 || status=$?
  [ "$(sed -n 1p "${roomy_dir}/attempts")" = "$(sed -n 2p "${roomy_dir}/attempts")" ] || {
    echo "FAIL: command changed with memory to spare: $(sed -n 2p "${roomy_dir}/attempts")"
    exit 1
  }

  # The counter counts finished evaluations only.
  [ "$(_ns_completed_evals "${stuck_dir}")" = "0" ] || {
    echo "FAIL: in-flight evaluation counted as completed"; exit 1
  }
  [ "$(_ns_completed_evals "${tmp}/absent")" = "0" ] || {
    echo "FAIL: missing run directory did not count zero"; exit 1
  }
  [ "$(_ns_completed_evals "${retry_dir}")" = "3" ] || {
    echo "FAIL: completed evaluations $(_ns_completed_evals "${retry_dir}"), want 3"; exit 1
  }

  # 0 retries runs once; success runs once and returns 0.
  local once_dir="${tmp}/once"
  mkdir -p "${once_dir}/chains"
  # shellcheck disable=SC2016
  run_with_retries 0 "${once_dir}" -1 2 -- sh -c 'echo a >>"$0"/attempts; exit 5' \
    "${once_dir}" >/dev/null 2>&1 || status=$?
  [ "$(_ns_count_lines "${once_dir}/attempts")" = "1" ] || { echo "FAIL: retries=0 retried"; exit 1; }
  # shellcheck disable=SC2016
  run_with_retries 2 "${once_dir}" -1 2 -- sh -c 'echo b >>"$0"/attempts' "${once_dir}" \
    >/dev/null 2>&1 || { echo "FAIL: success returned nonzero"; exit 1; }
  [ "$(_ns_count_lines "${once_dir}/attempts")" = "2" ] || { echo "FAIL: success re-ran"; exit 1; }
  grep -q 'stopped early' "${once_dir}/run.log" && { echo "FAIL: early-stop warning on a clean run"; exit 1; }
  # A success that PolyChord's nfail guard cut short says so (round 337).
  # shellcheck disable=SC2016
  run_with_retries 2 "${once_dir}" -1 2 -- sh -c \
    'echo c >>"$0"/attempts; echo "Warning, unable to proceed after    151: failed spawn events"' \
    "${once_dir}" >/dev/null 2>&1 || { echo "FAIL: early stop returned nonzero"; exit 1; }
  [ "$(_ns_count_lines "${once_dir}/attempts")" = "3" ] || { echo "FAIL: early stop re-ran"; exit 1; }
  grep -q 'WARNING: PolyChord stopped early' "${once_dir}/run.log" || {
    echo "FAIL: early stop not flagged"; exit 1
  }

  # A long attempt resets the retry budget. Fixture fails 3x then succeeds,
  # budget 1: reset off gives 2 attempts/exit 5, reset forced (window 0) 4/exit 0.
  local reset_dir="${tmp}/reset"
  mkdir -p "${reset_dir}/chains"
  # shellcheck disable=SC2016
  local flaky='n=$(ls "$0"/evaluations 2>/dev/null | wc -l | tr -d " ");
    mkdir -p "$0"/evaluations/eval-$n; echo {} >"$0"/evaluations/eval-$n/metrics.json;
    echo a >>"$0"/attempts;
    [ "$(wc -l <"$0"/attempts)" -ge 4 ] && exit 0; exit 5'
  status=0
  run_with_retries 1 "${reset_dir}" -1 2 -- sh -c "${flaky}" "${reset_dir}" \
    >/dev/null 2>&1 || status=$?
  [ "${status}" = "5" ] || { echo "FAIL: quick crash loop exit ${status}, want 5"; exit 1; }
  [ "$(_ns_count_lines "${reset_dir}/attempts")" = "2" ] || {
    echo "FAIL: crash loop ran $(_ns_count_lines "${reset_dir}/attempts") attempts, want 1 + 1 retry"
    exit 1
  }
  # run.log says why it gave up.
  grep -q "not retrying: 1 of 1 restarts used" "${reset_dir}/run.log" || {
    echo "FAIL: exhausted retry budget not explained in run.log"; exit 1
  }

  local long_dir="${tmp}/reset-long"
  mkdir -p "${long_dir}/chains"
  status=0
  # Not a call prefix: one on a shell function can outlive the call.
  NS_RETRY_RESET_SECONDS=0
  run_with_retries 1 "${long_dir}" -1 2 -- sh -c "${flaky}" "${long_dir}" \
    >/dev/null 2>&1 || status=$?
  [ "${status}" = "0" ] || { echo "FAIL: long-lived attempts exit ${status}, want 0"; exit 1; }
  [ "$(_ns_count_lines "${long_dir}/attempts")" = "4" ] || {
    echo "FAIL: reset gave $(_ns_count_lines "${long_dir}/attempts") attempts, want 4"; exit 1
  }
  # The reset never turns 0 retries into one.
  local never_dir="${tmp}/reset-never"
  mkdir -p "${never_dir}/chains"
  status=0
  run_with_retries 0 "${never_dir}" -1 2 -- sh -c "${flaky}" "${never_dir}" \
    >/dev/null 2>&1 || status=$?
  unset NS_RETRY_RESET_SECONDS
  [ "$(_ns_count_lines "${never_dir}/attempts")" = "1" ] || {
    echo "FAIL: retries=0 retried under the reset"; exit 1
  }

  # _ns_stall_watchdog kills a hung run, spares a scoring one. Fixtures use a
  # rank's argv since the kill matches by command line.
  cat >"${tmp}/polychord_stall.py" <<'PY'
import os, sys, time
run = sys.argv[sys.argv.index("--output-dir") + 1]
evals = os.path.join(run, "evaluations")
os.makedirs(evals, exist_ok=True)
banked = os.path.join(evals, "eval-%d" % len(os.listdir(evals)))
os.makedirs(banked)
open(os.path.join(banked, "metrics.json"), "w").write("{}")
with open(os.path.join(run, "attempts"), "a") as fh:
    fh.write("a\n")
if os.environ.get("STALL_FIXTURE_HANGS"):
    # Bounded, so a watchdog that never fires ends this check with a failure
    # rather than with a hang - the same fault it exists to catch.
    time.sleep(25)
else:
    # Slower than the poll interval and faster than the timeout, for longer
    # than the timeout: each poll window that sees no change must be forgiven
    # by the next evaluation rather than added to the last one.
    for i in range(8):
        time.sleep(1.5)
        step = os.path.join(evals, "eval-live-%d" % i)
        os.makedirs(step)
        open(os.path.join(step, "metrics.json"), "w").write("{}")
PY
  # Exported so the NS_STALL_TIMEOUT=0 case's child bash cannot pass vacuously.
  export NS_STALL_TIMEOUT=2 NS_STALL_POLL_SECONDS=1

  # Scored one evaluation then hung: killed, then retried.
  local hung_dir="${tmp}/hung" hung_start hung_elapsed
  mkdir -p "${hung_dir}/chains"
  hung_start="$(date +%s)"
  status=0
  STALL_FIXTURE_HANGS=1 run_with_retries 1 "${hung_dir}" -1 2 -- \
    python3 "${tmp}/polychord_stall.py" --output-dir "${hung_dir}" >/dev/null 2>&1 || status=$?
  hung_elapsed=$(($(date +%s) - hung_start))
  [ "${status}" != "0" ] || { echo "FAIL: a hung run exited 0"; exit 1; }
  [ "${hung_elapsed}" -lt 60 ] || { echo "FAIL: hung run took ${hung_elapsed}s to be killed"; exit 1; }
  [ "$(_ns_count_lines "${hung_dir}/attempts")" = "2" ] || {
    echo "FAIL: hung run ran $(_ns_count_lines "${hung_dir}/attempts") attempts, want 1 + 1 retry"
    exit 1
  }
  grep -q 'no evaluation has finished' "${hung_dir}/run.log" || {
    echo "FAIL: run.log does not say why the run was killed"; exit 1
  }

  # Gaps each under the timeout but summing past it must not be killed.
  local live_dir="${tmp}/live"
  mkdir -p "${live_dir}/chains"
  run_with_progress "${live_dir}" -1 2 -- \
    python3 "${tmp}/polychord_stall.py" --output-dir "${live_dir}" >/dev/null 2>&1 || {
    echo "FAIL: a run that kept scoring evaluations was killed"; exit 1
  }
  # A leaked watchdog would kill the next attempt into the same directory.
  sleep 3
  grep -q 'no evaluation has finished' "${live_dir}/run.log" && {
    echo "FAIL: watchdog outlived the run it was watching"; exit 1
  }

  # Without the traps, SIGTERM/Ctrl-C orphans the forked watchdog for up to
  # NS_STALL_TIMEOUT.
  local term_dir="${tmp}/term" watchdog
  mkdir -p "${term_dir}/chains"
  export NS_STALL_TIMEOUT=600 NS_STALL_POLL_SECONDS=1
  # $0 marks the watchdog (it inherits the argv); not this file's path, see the
  # NS_STALL_TIMEOUT=0 case.
  # shellcheck disable=SC2016  # $1..$3 are the sub-shell's, not ours
  STALL_FIXTURE_HANGS=1 bash -c '
    . "$1"; run_with_progress "$2" -1 2 -- python3 "$3" --output-dir "$2"' \
    ns-watchdog-signal "${BASH_SOURCE[0]}" "${term_dir}" "${tmp}/polychord_stall.py" \
    >/dev/null 2>&1 &
  local term_pid=$!
  sleep 3
  # By pid, not count: bug and fix both leave one process. As the run shell's
  # child, so other processes carrying the marker do not match.
  watchdog="$(pgrep -P "${term_pid}" -f ns-watchdog-signal | head -1)"
  [ -n "${watchdog}" ] || {
    echo "FAIL: no stall watchdog was started to leak"
    kill -9 "${term_pid}" 2>/dev/null || true
    exit 1
  }
  kill -TERM "${term_pid}" 2>/dev/null || true
  # Fixture left running: ending it would stop the watchdog via the normal path.
  sleep 2
  kill -0 "${watchdog}" 2>/dev/null && {
    kill -9 "${watchdog}" "${term_pid}" 2>/dev/null || true
    pkill -9 -f "$(ns_run_process_pattern "${term_dir}")" 2>/dev/null || true
    echo "FAIL: SIGTERM left the stall watchdog running"; exit 1
  }
  # Kill only the fixture: SIGKILLing the job prints "Killed" over the output.
  pkill -9 -f "$(ns_run_process_pattern "${term_dir}")" 2>/dev/null || true
  wait "${term_pid}" 2>/dev/null || true
  unset NS_STALL_TIMEOUT NS_STALL_POLL_SECONDS

  # 0 is off, the default.
  local off_dir="${tmp}/off"
  mkdir -p "${off_dir}/chains"
  export NS_STALL_TIMEOUT=0
  # $0 must not be this file's path, or the bottom guard re-runs the whole
  # self-check, hits the 8s timeout and passes vacuously.
  export STALL_FIXTURE_HANGS=1
  status=0
  # shellcheck disable=SC2016  # $1..$3 are the sub-shell's, not ours
  _ns_run_bounded 8 bash -c '
    . "$1"; run_with_progress "$2" -1 2 -- python3 "$3" --output-dir "$2"' \
    watchdog-off "${BASH_SOURCE[0]}" "${off_dir}" "${tmp}/polychord_stall.py" \
    >/dev/null 2>&1 || status=$?
  unset STALL_FIXTURE_HANGS
  [ "${status}" = "124" ] || {
    echo "FAIL: NS_STALL_TIMEOUT=0 still killed the run (exit ${status}, want 124)"; exit 1
  }
  pkill -9 -f "$(ns_run_process_pattern "${off_dir}")" 2>/dev/null || true
  unset NS_STALL_TIMEOUT NS_STALL_POLL_SECONDS

  # The kill pattern matches this run's ranks, not a prefix-named neighbour's.
  echo "polychord_r2d2.py --output-dir ${hung_dir} --nlive 50" \
    | grep -Eq "$(ns_run_process_pattern "${hung_dir}")" || {
    echo "FAIL: a rank of the run is not matched"; exit 1
  }
  echo "polychord_r2d2.py --output-dir ${hung_dir}-other --nlive 50" \
    | grep -Eq "$(ns_run_process_pattern "${hung_dir}")" && {
    echo "FAIL: a neighbouring run is matched"; exit 1
  }

  rm -rf "${tmp}"
  echo "progress-bar self-check passed"
}

if [ "${BASH_SOURCE[0]}" = "${0}" ]; then
  self_check
fi
