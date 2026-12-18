# orchid command telemetry hook (Sprint 14) — sourced from /etc/bash.bashrc.
#
# After each interactive command, emits one CODE_EXECUTED event (command line + exit
# status; never output) in the background. Silent and non-blocking: if ORCHID_SESSION_ID
# is unset or Kafka is down, nothing happens and the shell is unaffected.

if [[ $- == *i* ]] && [[ -n "${ORCHID_SESSION_ID:-}" ]]; then
  __orchid_last_hist=""
  __orchid_emit() {
    local status=$?
    local entry num cmd
    entry="$(HISTTIMEFORMAT='' history 1)"
    num="$(awk '{print $1}' <<<"$entry")"
    cmd="$(sed -E 's/^ *[0-9]+\*? *//' <<<"$entry")"
    if [[ -n "$num" && "$num" != "$__orchid_last_hist" && -n "$cmd" ]]; then
      __orchid_last_hist="$num"
      ( /opt/orchid/venv/bin/python /opt/orchid/emit_command.py "$status" "$cmd" \
          >/dev/null 2>&1 & )
    fi
    return $status
  }
  PROMPT_COMMAND="__orchid_emit${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
fi
