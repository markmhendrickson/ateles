"""Which calls of the Gmail command-line client need an approval: those that can send mail, or change or delete a draft.

The hook and the launcher both read this list. A call is recognised by its words
in order. An option that is not known counts as taking no value, so a call is
rather held back than let through. This module uses only the Python 3.9 standard library.
"""

GATED_CALLS = (
    (("gws", "gmail", "users", "drafts", "update"), "drafts update",
     "`drafts update` can consume a draft and deliver it. An inline approval for this draft is required."),
    (("gws", "gmail", "users", "drafts", "send"), "drafts send", "This delivers the draft."),
    (("gws", "gmail", "users", "drafts", "delete"), "drafts delete", "This permanently removes the draft."),
    (("gws", "gmail", "users", "messages", "send"), "messages send", "This delivers a message."),
    (("gws", "gmail", "+"), "gmail helper send", "The Gmail send and reply helpers deliver mail."),
)
HELPERS = frozenset(("+send", "+reply", "+reply-all", "+forward"))
VALUE_OPTIONS = frozenset((
    "--params --json --sanitize --format --output -o --upload --api-version "
    "--page-limit --page-delay --page-size --page-token --max --query --id "
    "--to --cc --bcc --subject --body --from --attach --message-id --fields "
    "--user --account --project --upload-content-type --raw"
).split())
SWITCH_OPTIONS = frozenset((
    "--page-all --dry-run --help -h --html --headers --labels --verbose -v"
).split())


def _words(args):
    """Keep whole argv values, skipping options and their known values."""
    result = []
    unknown_option = False
    preview = False
    options_end = False
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--" and not options_end:
            options_end = True
            index += 1
            continue
        if value.startswith("-") and not options_end:
            if value in VALUE_OPTIONS:
                index += 2
                unknown_option = False
            elif value in SWITCH_OPTIONS:
                if value in ("--help", "--dry-run", "-h") and not unknown_option:
                    preview = True
                unknown_option = False
                index += 1
            elif "=" in value:
                unknown_option = False
                index += 1
            else:
                unknown_option = True
                index += 1
            continue
        result.append(value)
        unknown_option = False
        index += 1
    return result, preview


def _service(args):
    """Where gws finds the service: the first word that is not an option. Before it only --api-version has a value.

    A single dash would be the service to gws, which refuses it. It counts as an option here, so that more is held back.
    """
    index = 0
    while index < len(args):
        if args[index] == "--api-version":
            index += 1
        elif not args[index].startswith("-"):
            return index
        index += 1
    return None


def gated_action(args):
    """Name the Gmail action that needs an approval, or None.

    The word right after an option such as --format looks like its value, but gws takes it as the service.
    Such a call is in doubt: it is held back if the words of an action stand anywhere in it, in order.
    """
    args = list(args)
    place = _service(args)
    if place is None:
        return None
    before = args[place - 1] if place else ""
    in_doubt = before.startswith("-") and before not in SWITCH_OPTIONS and "=" not in before
    if not _is_gmail(args[place]):
        return _action(args) if in_doubt else None  # without a doubt it is a call of another service
    if not in_doubt:
        return _action(args)
    call = [args[place], *args[:place], *args[place + 1:]]  # gws reads the rest as if the service had come first
    if _words(call)[1]:
        return None
    return _named([word for word in call if not word.startswith("-")])


def _is_gmail(word):
    return word == "gmail" or word.startswith("gmail:")


def _action(args):
    """Name the ordered Gmail action, excluding known option values."""
    words, preview = _words(args)
    service = next((index for index, word in enumerate(words)
                    if _is_gmail(word)), None)
    if service is None:
        return None
    if preview:
        return None
    return _named(words[service:])


def _named(words):
    """Name the action whose words stand in order after the service."""
    for call, label, _ in GATED_CALLS:
        target = call[1:]
        if target[-1] == "+":
            if any(word in HELPERS for word in words[1:]):
                return label
        elif _ordered(words[1:], target[1:]):
            return label
    return None


def is_gated_call(args):
    return gated_action(args) is not None


def _ordered(words, target):
    remaining = iter(words)
    return all(any(word == expected for word in remaining) for expected in target)
