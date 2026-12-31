"""Whether a call of the Gmail command-line client may run now, and if not, why and what to do.

The launcher in front of gws asks this before it starts anything. This module
starts nothing, prints nothing and reads no setting: the launcher hands over
the value of the approval setting and the id of the session. Which calls need an
approval stands in gmail_calls.py, the approvals themselves in gmail_approval.py.
An error that is not named here goes to the caller, which must then stop the call.
This module uses only the Python 3.9 standard library.
"""
from gmail_approval import DamagedApprovalError, use_approval, state_dir
from gmail_calls import gated_action

SETTING = "ATELES_ALLOW_GMAIL_SEND"
AGAIN = "ask the operator again and start the command again."


def check(args, approval_value, session_id):
    """Return (reason, used): why this call may not run, or None if it may; and whether it used up an approval.

    An approval is used up before the call starts. If the call then cannot
    start, the caller has to say that it needs a new one.
    """
    action = gated_action(args)
    if action is None:
        return None, False
    if approval_value != "1":
        return (f"This Gmail call ({action}) needs its own approval; one approval covers one call. Show the operator exactly "
                f"what it does; after their yes, start the command with {SETTING}=1 in front of it."), False
    if not session_id:
        return (f"This Gmail call ({action}) has no session, and an approval belongs to a session. "
                "Run it from the Claude or Codex session in which the operator approved it."), False
    try:
        approved = use_approval(action, session_id=session_id, approval_value=approval_value)
    except DamagedApprovalError:
        return f"The approval record of this session is damaged. Wait ten minutes, then {AGAIN}", False
    except OSError as exc:
        return f"The approval record cannot be used ({exc}). Check the folder {state_dir()}, then {AGAIN}", False
    if not approved:
        return (f"No open approval covers this Gmail call ({action}). One approval covers one call of the kind that "
                f"the approved command shows, for ten minutes. {AGAIN[0].upper()}{AGAIN[1:]}"), False
    return None, True
