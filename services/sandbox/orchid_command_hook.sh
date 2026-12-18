# orchid command telemetry hook (Sprint 14) — sourced from /etc/bash.bashrc.
#
# After each interactive command, emits one CODE_EXECUTED event (command line + exit
# status; never output) in the background. Silent and non-blocking: if no session is bound
# or Kafka is down, nothing happens and the shell is unaffected.
#
# The session is read at every prompt, from ORCHID_SESSION_ID or from the file the
# orchestrator writes when it binds a session to this sandbox (and removes at teardown),
# so a long-lived sandbox container attributes commands to the session that is running.

ORCHID_SESSION_FILE="${ORCHID_SESSION_FILE:-/run/orchid/session_id}"

if [[ $- == *i* ]]; then
  __orchid_last_hist=""
  __orchid_started=""
  __orchid_emit() {
    local status=$?
    # Every command must get its own history number, repeats included: the default
    # HISTCONTROL=ignoreboth (set by ~/.bashrc, after this file) would hide a re-run
    # `pytest`, which is exactly the verification step scoring looks for.
    HISTCONTROL=""
    HISTIGNORE=""
    local entry num cmd sid
    entry="$(HISTTIMEFORMAT='' history 1)"
    num="$(awk '{print $1}' <<<"$entry")"
    if [[ -z "$__orchid_started" ]]; then
      # First prompt: the last history entry is from an earlier shell, not a new command.
      __orchid_started=1
      __orchid_last_hist="$num"
      return $status
    fi
    if [[ -z "$num" || "$num" == "$__orchid_last_hist" ]]; then
      return $status
    fi
    __orchid_last_hist="$num"
    sid="${ORCHID_SESSION_ID:-}"
    if [[ -z "$sid" && -r "$ORCHID_SESSION_FILE" ]]; then
      sid="$(<"$ORCHID_SESSION_FILE")"
    fi
    cmd="$(sed -E 's/^ *[0-9]+\*? *//' <<<"$entry")"
    if [[ -n "$sid" && -n "$cmd" ]]; then
      ( ORCHID_SESSION_ID="$sid" /opt/orchid/venv/bin/python /opt/orchid/emit_command.py \
          "$status" "$cmd" >/dev/null 2>&1 & )
    fi
    return $status
  }
  PROMPT_COMMAND="__orchid_emit${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
fi
