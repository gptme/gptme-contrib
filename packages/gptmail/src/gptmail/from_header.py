"""Read the one sender of a mail."""

from email.utils import getaddresses


def single_sender(from_header: str) -> str:
    """The address of a From header that names exactly one mailbox, else "".

    ``check-unreplied`` skips mail for which this is empty and
    ``forward-untrusted`` sends that mail to the operator, so both must ask here:
    where they disagree, nobody reads the mail.
    """
    addresses = getaddresses([from_header])
    if len(addresses) != 1:
        return ""
    sender = addresses[0][1]
    return sender if sender.count("@") == 1 and all(sender.split("@")) else ""
