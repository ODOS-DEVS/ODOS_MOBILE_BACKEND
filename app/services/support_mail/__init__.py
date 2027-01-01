"""The support mailbox: reading it, and answering from the admin.

    parsing   an email's bytes -> who wrote, what they said, what they attached
    intake    a parsed email -> the conversation it belongs to
    mailbox   asks Gmail for new mail and hands it to intake
    sending   a reply -> the customer's inbox
"""
