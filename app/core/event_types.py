"""Canonical system event type constants."""

# User lifecycle
USER_SIGNUP = "user.signup"
USER_LOGIN = "user.login"
USER_LOGIN_FAILED = "user.login_failed"
USER_LOGOUT = "user.logout"
USER_GOOGLE_AUTH = "user.google_auth"
USER_APPLE_AUTH = "user.apple_auth"
USER_PROFILE_UPDATED = "user.profile_updated"

# Commerce (also mirrored from behavior where applicable)
PRODUCT_VIEW = "commerce.product_view"
SEARCH_QUERY = "commerce.search_query"
CART_UPDATED = "commerce.cart_updated"
CHECKOUT_STARTED = "commerce.checkout_started"
PAYMENT_ATTEMPT = "commerce.payment_attempt"
ORDER_CREATED = "commerce.order_created"
ORDER_STATUS_CHANGED = "commerce.order_status_changed"

# Admin operations
ADMIN_PRODUCT_MUTATION = "admin.product_mutation"
ADMIN_PRICE_CHANGED = "admin.price_changed"
ADMIN_INVENTORY_CHANGED = "admin.inventory_changed"
ADMIN_USER_MUTATION = "admin.user_mutation"
ADMIN_ROLE_CHANGED = "admin.role_changed"
ADMIN_ORDER_MUTATION = "admin.order_mutation"
ADMIN_REFUND_MUTATION = "admin.refund_mutation"
ADMIN_VENDOR_MUTATION = "admin.vendor_mutation"
ADMIN_FINANCE_MUTATION = "admin.finance_mutation"
ADMIN_SETTINGS_MUTATION = "admin.settings_mutation"
ADMIN_REPORT_RESOLVED = "admin.report_resolved"

# Administration of administrators. Separated from ADMIN_ROLE_CHANGED (which
# covers a user's platform role) because who may administer what is the thing
# an audit is most often reconstructing after the fact.
ADMIN_INVITED = "admin.invited"
ADMIN_INVITATION_ACCEPTED = "admin.invitation_accepted"
ADMIN_INVITATION_REVOKED = "admin.invitation_revoked"
ADMIN_INVITATION_RESENT = "admin.invitation_resent"
ADMIN_ACCOUNT_UPDATED = "admin.account_updated"
ADMIN_ACCOUNT_DEACTIVATED = "admin.account_deactivated"
ADMIN_ACCOUNT_REACTIVATED = "admin.account_reactivated"
ADMIN_ROLES_ASSIGNED = "admin.roles_assigned"
ADMIN_PERMISSION_OVERRIDDEN = "admin.permission_overridden"
ADMIN_RBAC_ROLE_CREATED = "admin.rbac_role_created"
ADMIN_RBAC_ROLE_UPDATED = "admin.rbac_role_updated"
ADMIN_RBAC_ROLE_DEACTIVATED = "admin.rbac_role_deactivated"

# Promotions
PROMO_CREATED = "promo.created"
PROMO_UPDATED = "promo.updated"
PROMO_DELETED = "promo.deleted"
PROMO_APPLIED = "promo.applied"
PROMO_REJECTED = "promo.rejected"

# System / security
API_REQUEST_FAILED = "system.api_request_failed"
AUTH_FAILURE = "system.auth_failure"
RATE_LIMIT_TRIGGERED = "system.rate_limit_triggered"
SUSPICIOUS_ACTIVITY = "system.suspicious_activity"

ACTOR_USER = "user"
ACTOR_ADMIN = "admin"
ACTOR_SYSTEM = "system"
ACTOR_ANONYMOUS = "anonymous"

# Delivery (realtime over /api/ws; see app/services/delivery_realtime.py).
# Payloads never carry a handover code, an address or a customer's contact.
# What an open app must look at again: the person's own rights or shop status.
ACCOUNT_UPDATED = "account.updated"
DELIVERY_OFFERED = "delivery.offered"
DELIVERY_OFFER_CLOSED = "delivery.offer_closed"
DELIVERY_ASSIGNED = "delivery.assigned"
DELIVERY_STATUS_CHANGED = "delivery.status_changed"
DELIVERY_CODE_LOCKED = "delivery.code_locked"
