from __future__ import annotations

from html import escape

import requests

from app.core.config import settings
from app.services.email_design import (
    SUPPORT_PHONE,
    button,
    code_block,
    facts,
    greeting_name,
    headline,
    html_to_text,
    mail_link,
    page,
    paragraph,
    quoted,
    small_print,
    storefront_url,
    support_email,
)

#: The live endpoint, and the value `settings.brevo_base_url` defaults to. Kept as the
#: fallback inside `_brevo_endpoint` so an explicitly blank BREVO_BASE_URL still sends
#: somewhere real rather than to an empty URL.
BREVO_TRANSACT_ENDPOINT = "https://api.brevo.com/v3/smtp/email"


def _brevo_endpoint() -> str:
    """Where a transactional send goes.

    Read at call time rather than bound at import, so a test or a local stack can repoint it
    through settings without depending on module import order.
    """
    return settings.brevo_base_url.strip() or BREVO_TRANSACT_ENDPOINT

def _plain_name(full_name: str | None) -> str:
    """`greeting_name` for the plain-text part, where nothing needs escaping."""
    words = (full_name or "").split()
    return words[0] if words else "there"


def _text_footer() -> str:
    return (
        "\n\n--\nODOS\n"
        f"Need a hand? Reply to this email or WhatsApp us on {SUPPORT_PHONE}.\n{storefront_url()}"
    )


def render_email_verification_email(
    *,
    full_name: str | None,
    code: str,
    expires_in_minutes: int,
) -> tuple[str, str, str]:
    # The code comes first in the subject, so it can be read without opening the email.
    subject = f"{code} is your ODOS code"
    html_content = page(
        preview=f"Your code is {code}. It works for {expires_in_minutes} minutes.",
        body=(
            headline("Confirm your email")
            + paragraph(f"Hi {greeting_name(full_name)}, enter this code to finish creating your ODOS account.")
            + code_block(code)
            + small_print(f"It works for {expires_in_minutes} minutes. After that, ask for a new one.")
            + small_print("Didn’t sign up for ODOS? Ignore this email. Nothing happens without the code.", last=True)
        ),
        reason="You got this because this address was used to sign up for ODOS.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        f"Your ODOS code: {code}\n\n"
        f"Enter it to finish creating your ODOS account. It works for {expires_in_minutes} minutes.\n\n"
        "Didn't sign up for ODOS? Ignore this email. Nothing happens without the code."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_transactional_email(
    *,
    to_email: str,
    to_name: str | None,
    subject: str,
    html_content: str,
    text_content: str,
) -> None:
    from app.services.email_outbox import outbox_is_active, store_email

    if outbox_is_active():
        store_email(to_email=to_email, to_name=to_name, subject=subject,
                    text_content=text_content, html_content=html_content)
        return

    if not settings.brevo_is_configured:
        raise RuntimeError("Brevo email sending is not configured.")

    response = requests.post(
        _brevo_endpoint(),
        headers={
            "accept": "application/json",
            "api-key": settings.brevo_api_key,
            "content-type": "application/json",
        },
        json={
            "sender": {
                "name": settings.brevo_sender_name,
                "email": settings.brevo_sender_email,
            },
            "to": [
                {
                    "email": to_email,
                    **({"name": to_name} if to_name else {}),
                }
            ],
            # Mail leaves from an address nobody reads; an answer goes to one somebody does.
            "replyTo": {"email": support_email(), "name": "ODOS Support"},
            "subject": subject,
            "htmlContent": html_content,
            "textContent": text_content,
        },
        timeout=15,
    )

    if response.status_code != 201:
        raise RuntimeError(
            f"Brevo email send failed with status {response.status_code}: {response.text}"
        )


def send_email_verification_code(
    *,
    to_email: str,
    to_name: str | None,
    code: str,
) -> None:
    subject, html_content, text_content = render_email_verification_email(
        full_name=to_name,
        code=code,
        expires_in_minutes=settings.email_verification_code_expire_minutes,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_password_reset_email(
    *,
    full_name: str | None,
    code: str,
    expires_in_minutes: int,
) -> tuple[str, str, str]:
    subject = "Reset your ODOS password"
    html_content = page(
        preview=f"Your reset code is {code}. It works for {expires_in_minutes} minutes.",
        body=(
            headline("Reset your password")
            + paragraph(f"Hi {greeting_name(full_name)}, enter this code to choose a new password.")
            + code_block(code)
            + small_print(f"It works for {expires_in_minutes} minutes. Never share it. ODOS will not ask you for it.")
            + small_print("Didn’t ask for this? Ignore this email and your password stays the same.", last=True)
        ),
        reason="You got this because someone asked to reset the password of your ODOS account.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        f"Your ODOS password reset code: {code}\n\n"
        f"It works for {expires_in_minutes} minutes. Never share it. ODOS will not ask you for it.\n\n"
        "Didn't ask for this? Ignore this email and your password stays the same."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_password_reset_code(
    *,
    to_email: str,
    to_name: str | None,
    code: str,
) -> None:
    subject, html_content, text_content = render_password_reset_email(
        full_name=to_name,
        code=code,
        expires_in_minutes=settings.password_reset_code_expire_minutes,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_email_verified_success_email(
    *,
    full_name: str | None,
) -> tuple[str, str, str]:
    subject = "Welcome to ODOS"
    html_content = page(
        preview="Your email is confirmed and your account is ready.",
        body=(
            headline("Your account is ready")
            + paragraph(f"Hi {greeting_name(full_name)}, your email is confirmed. Welcome to ODOS.")
            + paragraph("Shop from markets and shops across Ghana, pay with mobile money or card, and have it brought to your door.")
            + button("Start shopping", storefront_url())
            + small_print("Didn’t open an ODOS account? Reply to this email and we’ll look into it.", last=True)
        ),
        reason="You got this because you confirmed your email on ODOS.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        "Your email is confirmed. Welcome to ODOS.\n\n"
        "Shop from markets and shops across Ghana, pay with mobile money or card, and have it brought to your door.\n\n"
        f"Start shopping: {storefront_url()}\n\n"
        "Didn't open an ODOS account? Reply to this email and we'll look into it."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_email_verified_success(
    *,
    to_email: str,
    to_name: str | None,
) -> None:
    subject, html_content, text_content = render_email_verified_success_email(
        full_name=to_name,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_password_changed_success_email(
    *,
    full_name: str | None,
) -> tuple[str, str, str]:
    subject = "Your ODOS password was changed"
    html_content = page(
        preview="If this was you, there is nothing to do.",
        body=(
            headline("Your password was changed")
            + paragraph(f"Hi {greeting_name(full_name)}, the password of your ODOS account was just changed. If that was you, there is nothing to do.")
            + paragraph(
                "<strong>If it wasn’t you,</strong> choose “Forgot password” on the sign-in screen now, "
                f"then write to {mail_link(support_email())} so we can check your account with you.",
                last=True,
            )
        ),
        reason="We send this every time the password of an ODOS account changes.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        "The password of your ODOS account was just changed. If that was you, there is nothing to do.\n\n"
        "If it wasn't you, choose \"Forgot password\" on the sign-in screen now, "
        f"then write to {support_email()} so we can check your account with you."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_password_changed_success(
    *,
    to_email: str,
    to_name: str | None,
) -> None:
    subject, html_content, text_content = render_password_changed_success_email(
        full_name=to_name,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_vendor_application_pending_email(
    *,
    full_name: str | None,
    store_name: str,
    business_category: str,
    submitted_at_label: str,
) -> tuple[str, str, str]:
    shop = store_name.strip() or "your shop"
    category = business_category.strip() or "Not given"
    subject = f"We have your application for {shop}"
    html_content = page(
        preview="A person will read it and answer you within a couple of days.",
        body=(
            headline("We have your application")
            + paragraph(f"Hi {greeting_name(full_name)}, thank you for asking to sell on ODOS. This is what you sent us.")
            + facts([("Shop", shop), ("Category", category), ("Sent", submitted_at_label)])
            + paragraph("Someone on our team reads every application. You will hear from us either way, usually within a couple of days.")
            + small_print("Something wrong above? Reply to this email and tell us.", last=True)
        ),
        reason="You got this because you applied to sell on ODOS.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        "Thank you for asking to sell on ODOS. This is what you sent us.\n\n"
        f"Shop: {shop}\nCategory: {category}\nSent: {submitted_at_label}\n\n"
        "Someone on our team reads every application. You will hear from us either way, usually within a couple of days.\n\n"
        "Something wrong above? Reply to this email and tell us."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_vendor_application_pending_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    business_category: str,
    submitted_at_label: str,
) -> None:
    subject, html_content, text_content = render_vendor_application_pending_email(
        full_name=to_name,
        store_name=store_name,
        business_category=business_category,
        submitted_at_label=submitted_at_label,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_vendor_application_approved_email(
    *,
    full_name: str | None,
    store_name: str,
) -> tuple[str, str, str]:
    shop = store_name.strip() or "your shop"
    seller_center = f"{storefront_url()}/seller"
    subject = f"{shop} is approved to sell on ODOS"
    html_content = page(
        preview="Your Seller Center is open. Add your first products.",
        body=(
            headline(f"{escape(shop)} is approved")
            + paragraph(f"Hi {greeting_name(full_name)}, welcome to ODOS. Your Seller Center is open.")
            + paragraph("Add your products with photos, prices and stock. Your orders, messages from shoppers and earnings are all in the same place.")
            + button("Open Seller Center", seller_center)
            + small_print("Stuck on anything while setting up? Reply to this email.", last=True)
        ),
        reason="You got this because you applied to sell on ODOS.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        f"{shop} is approved. Welcome to ODOS. Your Seller Center is open:\n{seller_center}\n\n"
        "Add your products with photos, prices and stock. Your orders, messages from shoppers and earnings are all in the same place.\n\n"
        "Stuck on anything while setting up? Reply to this email."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_vendor_application_approved_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
) -> None:
    subject, html_content, text_content = render_vendor_application_approved_email(
        full_name=to_name,
        store_name=store_name,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def render_vendor_application_rejected_email(
    *,
    full_name: str | None,
    store_name: str,
    reason: str,
) -> tuple[str, str, str]:
    """What to change, and how to apply again.

    The reviewer's words are the point of this email, so they are quoted as
    written. It never says "rejected": applying again is expected, and the form
    still holds the person's answers.
    """
    shop = store_name.strip() or "your shop"
    changes = reason.strip() or "Please check your shop's details and apply again."
    apply_again = f"{storefront_url()}/account?tab=vendor"
    subject = f"Your application for {shop} needs a few changes"
    html_content = page(
        preview="See what to change, then apply again.",
        body=(
            headline(f"A few changes for {escape(shop)}")
            + paragraph(f"Hi {greeting_name(full_name)}, we read your application and can’t approve it yet.")
            + quoted("What to change", changes)
            + paragraph("Your answers are still in the form, so you only need to change what is mentioned above.")
            + button("Apply again", apply_again)
            + small_print("Not sure what we mean? Reply to this email and we’ll explain.", last=True)
        ),
        reason="You got this because you applied to sell on ODOS.",
    )
    text_content = (
        f"Hi {_plain_name(full_name)},\n\n"
        f"We read your application for {shop} and can't approve it yet.\n\n"
        f"What to change:\n{changes}\n\n"
        "Your answers are still in the form, so you only need to change what is mentioned above.\n\n"
        f"Apply again: {apply_again}\n\n"
        "Not sure what we mean? Reply to this email and we'll explain."
        + _text_footer()
    )
    return subject, html_content, text_content


def send_vendor_application_rejected_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    reason: str,
) -> None:
    subject, html_content, text_content = render_vendor_application_rejected_email(
        full_name=to_name,
        store_name=store_name,
        reason=reason,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def _render_admin_alert_email(
    *,
    title: str,
    summary: str,
    rows: list[tuple[str, str]],
    cta_label: str,
    cta_url: str | None,
) -> tuple[str, str]:
    """Tells the ODOS team that something needs a decision.

    `summary` is HTML: callers bold the names in it and escape them.
    """
    html_content = page(
        preview=html_to_text(summary),
        body=(
            headline(escape(title))
            + paragraph(summary)
            + facts(rows)
            + (button(cta_label, cta_url) if cta_url else "")
        ),
        reason="Sent to the ODOS team.",
        for_staff=True,
    )
    lines = [title, "", html_to_text(summary), "", *(f"{label}: {value}" for label, value in rows)]
    if cta_url:
        lines += ["", f"{cta_label}: {cta_url}"]
    return html_content, "\n".join(lines)


def send_admin_vendor_application_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    business_category: str,
    applicant_name: str,
    city: str,
    region: str,
    submitted_at_label: str,
    application_id: str,
    admin_panel_url: str,
) -> None:
    subject = f"New vendor application: {store_name}"
    html_content, text_content = _render_admin_alert_email(
        title="A shop wants to join",
        summary=f"<strong>{escape(applicant_name)}</strong> applied to sell on ODOS as <strong>{escape(store_name)}</strong>.",
        rows=[
            ("Shop", store_name),
            ("Category", business_category),
            ("Location", f"{city}, {region}"),
            ("Applicant", applicant_name),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review application",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/vendor-applications/full/{application_id}"
            if admin_panel_url
            else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_withdrawal_request_email(
    *,
    to_email: str,
    to_name: str | None,
    vendor_name: str,
    store_name: str,
    amount_label: str,
    payout_method: str,
    submitted_at_label: str,
    withdrawal_id: str,
    admin_panel_url: str,
) -> None:
    subject = f"Vendor withdrawal request: {amount_label}"
    html_content, text_content = _render_admin_alert_email(
        title="Withdrawal to review",
        summary=f"<strong>{escape(vendor_name)}</strong> ({escape(store_name)}) requested a withdrawal of <strong>{escape(amount_label)}</strong>.",
        rows=[
            ("Vendor", vendor_name),
            ("Shop", store_name),
            ("Amount", amount_label),
            ("Payout method", payout_method),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review withdrawal",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/payouts/full/{withdrawal_id}"
            if admin_panel_url
            else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_delivery_problem_email(
    *,
    to_email: str,
    to_name: str | None,
    order_number: str,
    customer_name: str,
    store_name: str,
    reason_label: str,
    details: str | None,
    reported_at_label: str,
    order_id: str,
    admin_panel_url: str,
) -> None:
    subject = f"Delivery problem reported: order #{order_number}"
    html_content, text_content = _render_admin_alert_email(
        title="Delivery problem",
        summary=(
            f"<strong>{escape(customer_name)}</strong> reported a delivery problem on order "
            f"<strong>#{escape(order_number)}</strong>. The shop is not paid until this is settled."
        ),
        rows=[
            ("Order", f"#{order_number}"),
            ("Shop", store_name),
            ("Customer", customer_name),
            ("Reason", reason_label),
            ("Details", details or "None"),
            ("Reported", reported_at_label),
        ],
        cta_label="Open Delivery Ops",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/orders/full/{order_id}" if admin_panel_url else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_return_request_email(
    *,
    to_email: str,
    to_name: str | None,
    customer_name: str,
    order_number: str,
    item_title: str,
    request_type: str,
    quantity: int,
    submitted_at_label: str,
    return_request_id: str,
    admin_panel_url: str,
) -> None:
    subject = f"Return request: order #{order_number}"
    html_content, text_content = _render_admin_alert_email(
        title="Return to review",
        summary=(
            f"<strong>{escape(customer_name)}</strong> requested a {escape(request_type)} on order "
            f"<strong>#{escape(order_number)}</strong>."
        ),
        rows=[
            ("Order", f"#{order_number}"),
            ("Item", item_title),
            ("Type", request_type.capitalize()),
            ("Quantity", str(quantity)),
            ("Customer", customer_name),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review request",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/returns/full/{return_request_id}"
            if admin_panel_url
            else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_suspended_vendor_orders_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    open_orders: int,
    order_numbers: list[str],
    vendor_id: str,
    admin_panel_url: str,
) -> None:
    """A vendor was suspended while holding paid orders nobody can now fulfil (BIZ-020)."""
    subject = f"{store_name} suspended with {open_orders} open order{'s' if open_orders != 1 else ''}"
    shown = ", ".join(f"#{n}" for n in order_numbers[:10])
    if len(order_numbers) > 10:
        shown += f" and {len(order_numbers) - 10} more"
    html_content, text_content = _render_admin_alert_email(
        title="Suspended shop has open orders",
        summary=(
            f"<strong>{escape(store_name)}</strong> was suspended with paid orders still open. "
            "The shop can no longer send them. Decide whether to cancel and refund."
        ),
        rows=[
            ("Shop", store_name),
            ("Open orders", str(open_orders)),
            ("Orders", shown or "None"),
        ],
        cta_label="Review vendor",
        cta_url=f"{admin_panel_url.rstrip('/')}/vendors/{vendor_id}" if admin_panel_url else None,
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_flash_sale_nomination_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    product_title: str,
    submitted_at_label: str,
    admin_panel_url: str,
) -> None:
    subject = f"Flash sale nomination: {product_title}"
    html_content, text_content = _render_admin_alert_email(
        title="Flash sale nomination",
        summary=(
            f"<strong>{escape(store_name)}</strong> nominated <strong>{escape(product_title)}</strong> "
            "for a flash sale."
        ),
        rows=[
            ("Shop", store_name),
            ("Product", product_title),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review nominations",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/flash-sale-events/full" if admin_panel_url else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_campaign_opt_in_email(
    *,
    to_email: str,
    to_name: str | None,
    vendor_name: str,
    campaign_title: str,
    product_title: str,
    submitted_at_label: str,
    admin_panel_url: str,
) -> None:
    subject = f"Campaign opt-in: {campaign_title}"
    html_content, text_content = _render_admin_alert_email(
        title="Campaign opt-in",
        summary=(
            f"<strong>{escape(vendor_name)}</strong> submitted <strong>{escape(product_title)}</strong> "
            f"for the <strong>{escape(campaign_title)}</strong> campaign."
        ),
        rows=[
            ("Campaign", campaign_title),
            ("Product", product_title),
            ("Vendor", vendor_name),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review campaign",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/merchandising-campaigns/full"
            if admin_panel_url
            else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )


def send_admin_voucher_review_email(
    *,
    to_email: str,
    to_name: str | None,
    store_name: str,
    voucher_code: str,
    voucher_title: str,
    reward_text: str,
    submitted_at_label: str,
    voucher_id: str,
    admin_panel_url: str,
) -> None:
    subject = f"Vendor voucher awaiting approval: {voucher_code}"
    html_content, text_content = _render_admin_alert_email(
        title="Voucher to approve",
        summary=f"<strong>{escape(store_name)}</strong> made a voucher that needs your approval.",
        rows=[
            ("Shop", store_name),
            ("Code", voucher_code),
            ("Title", voucher_title),
            ("Reward", reward_text),
            ("Submitted", submitted_at_label),
        ],
        cta_label="Review voucher",
        cta_url=(
            f"{admin_panel_url.rstrip('/')}/vouchers/full/{voucher_id}"
            if admin_panel_url
            else None
        ),
    )
    send_transactional_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
    )
