from app.models.account import PaymentMethodType, SavedAddress, SavedPaymentMethod
from app.models.admin_rbac import (
    AdminInvitation,
    AdminInvitationRole,
    AdminPermission,
    AdminPermissionOverride,
    AdminRole,
    AdminRolePermission,
    AdminUserRole,
)
from app.models.assistant import (
    AssistantConversation,
    AssistantMessage,
    AssistantMessageFeedback,
    AssistantMessageRole,
)
from app.models.catalog import (
    Category,
    FlashSaleEvent,
    FlashSaleEventProduct,
    FlashSaleNomination,
    FlashSaleReminder,
    Market,
    MerchandisingCampaign,
    MerchandisingCampaignCategory,
    MerchandisingCampaignOptIn,
    MerchandisingCampaignProduct,
    MerchandisingCampaignStore,
    Product,
    PromoBanner,
    SavedStore,
    Store,
    StoreSection,
    StoreSectionProduct,
)
from app.models.chat import ChatMessage, ChatThread, ChatThreadType, SupportChatStatus
from app.models.courier import (
    Courier,
    CourierApplication,
    CourierStatus,
    CourierWallet,
    CourierWalletTransaction,
    CourierWithdrawalRequest,
    DeliveryOffer,
    VehicleType,
)
from app.models.delivery import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    Delivery,
    DeliveryAttempt,
    DeliveryEvent,
    DeliveryStatus,
)
from app.models.delivery_settings import DeliverySettings
from app.models.delivery_trip import DayBooking, DeliveryTrip, RiderAlert
from app.models.delivery_zone import DeliveryZone, VendorRiderInvite
from app.models.guide import GuideVideo
from app.models.homepage import (
    LAYOUT_ARCHIVED,
    LAYOUT_DRAFT,
    LAYOUT_PUBLISHED,
    LAYOUT_STATUSES,
    HomepageLayout,
)
from app.models.inventory import InventoryMovement
from app.models.loyalty import LoyaltyAccount, LoyaltyTierBenefit, LoyaltyTransaction
from app.models.negotiation import (
    ActorRole,
    AgreementStatus,
    NegotiationAgreement,
    NegotiationOffer,
    NegotiationStatus,
    OfferStatus,
    PriceNegotiation,
)
from app.models.notification import NotificationEvent, NotificationRead
from app.models.order import (
    Order,
    OrderItem,
    OrderPackage,
    OrderStatusEvent,
    ReturnRequest,
    ReturnStatusEvent,
    Review,
)
from app.models.order_refund import OrderRefund
from app.models.payment import (
    PaymentTransaction,
    PaymentWebhookEvent,
    PlatformLedgerEntry,
    PlatformTreasuryAccount,
)
from app.models.payout_settings import PayoutSettings
from app.models.promo_analytics import PromoAnalyticsEvent
from app.models.resource import (
    Resource,
    ResourceBookmark,
    ResourceCategory,
    ResourceFeedback,
    ResourcePlayEvent,
    ResourceSearchMiss,
    ResourceSection,
    ResourceSuggestion,
    ResourceView,
)
from app.models.safety import ContentReport, UserBlock
from app.models.service import (
    Booking,
    BookingAddon,
    BookingStatusEvent,
    ProviderProject,
    ProviderProjectImage,
    ProviderTeamMember,
    Service,
    ServiceAddon,
    ServiceAvailabilityException,
    ServiceAvailabilityRule,
    ServiceCategory,
    ServiceImage,
    ServicePackage,
    ServiceQuotation,
    ServiceReview,
)
from app.models.session import EndedSession
from app.models.shopper_alerts import PriceAlert, SavedSearch
from app.models.system_event_log import SystemEventLog
from app.models.user import (
    AuthProvider,
    CartItem,
    User,
    UserAuthAccount,
    UserRole,
    VendorStatus,
    WishlistItem,
)
from app.models.user_behavior import UserBehaviorEvent
from app.models.user_verified_phone import UserVerifiedPhone
from app.models.vendor import VendorApplication
from app.models.voucher import OrderAppliedVoucher, Voucher, VoucherAssignment, VoucherRedemption
from app.models.wallet import (
    CustomerWallet,
    CustomerWalletTopUp,
    CustomerWalletTransaction,
    VendorWallet,
    VendorWalletTransaction,
    VendorWithdrawalRequest,
)

__all__ = [
    "ContentReport",
    "UserBlock",
    "EndedSession",
    "PriceAlert",
    "SavedSearch",
    "HomepageLayout",
    "LAYOUT_ARCHIVED",
    "LAYOUT_DRAFT",
    "LAYOUT_PUBLISHED",
    "LAYOUT_STATUSES",
    "AdminInvitation",
    "AdminInvitationRole",
    "AdminPermission",
    "AdminPermissionOverride",
    "AdminRole",
    "AdminRolePermission",
    "AdminUserRole",
    "Booking",
    "BookingAddon",
    "BookingStatusEvent",
    "Service",
    "ServiceAddon",
    "ServiceAvailabilityException",
    "ServiceAvailabilityRule",
    "ServiceCategory",
    "ProviderProject",
    "ProviderProjectImage",
    "ProviderTeamMember",
    "ServiceImage",
    "ServicePackage",
    "ServiceQuotation",
    "ServiceReview",

    "AssistantConversation",
    "AssistantMessage",
    "AssistantMessageFeedback",
    "AssistantMessageRole",
    "AuthProvider",
    "Category",
    "FlashSaleEvent",
    "FlashSaleEventProduct",
    "FlashSaleReminder",
    "FlashSaleNomination",
    "CartItem",
    "ChatMessage",
    "ChatThread",
    "ChatThreadType",
    "Courier",
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "CourierApplication",
    "CourierStatus",
    "CourierWallet",
    "CourierWalletTransaction",
    "CourierWithdrawalRequest",
    "Delivery",
    "DeliveryAttempt",
    "DeliveryEvent",
    "DeliveryOffer",
    "DeliveryStatus",
    "VehicleType",
    "CustomerWallet",
    "CustomerWalletTopUp",
    "CustomerWalletTransaction",
    "DeliverySettings",
    "PayoutSettings",
    "DayBooking",
    "DeliveryTrip",
    "RiderAlert",
    "DeliveryZone",
    "VendorRiderInvite",
    "InventoryMovement",
    "SupportChatStatus",
    "Market",
    "MerchandisingCampaign",
    "MerchandisingCampaignCategory",
    "MerchandisingCampaignOptIn",
    "MerchandisingCampaignProduct",
    "MerchandisingCampaignStore",
    "NotificationEvent",
    "NotificationRead",
    "Order",
    "OrderItem",
    "OrderPackage",
    "OrderStatusEvent",
    "PaymentTransaction",
    "PaymentWebhookEvent",
    "ReturnRequest",
    "ReturnStatusEvent",
    "PaymentMethodType",
    "PlatformLedgerEntry",
    "PlatformTreasuryAccount",
    "Product",
    "PromoAnalyticsEvent",
    "GuideVideo",
    "Resource",
    "ResourceBookmark",
    "ResourceCategory",
    "ResourceFeedback",
    "ResourcePlayEvent",
    "ResourceSearchMiss",
    "ResourceSection",
    "ResourceSuggestion",
    "ResourceView",
    "PromoBanner",
    "Review",
    "SavedAddress",
    "SavedPaymentMethod",
    "Store",
    "ActorRole",
    "OrderRefund",
    "AgreementStatus",
    "NegotiationAgreement",
    "NegotiationOffer",
    "NegotiationStatus",
    "OfferStatus",
    "PriceNegotiation",
    "SavedStore",
    "StoreSection",
    "StoreSectionProduct",
    "SystemEventLog",
    "User",
    "UserAuthAccount",
    "UserBehaviorEvent",
    "UserVerifiedPhone",
    "UserRole",
    "VendorWallet",
    "VendorWalletTransaction",
    "VendorWithdrawalRequest",
    "VendorApplication",
    "VendorStatus",
    "VoucherAssignment",
    "Voucher",
    "VoucherRedemption",
    "OrderAppliedVoucher",
    "LoyaltyAccount",
    "LoyaltyTransaction",
    "LoyaltyTierBenefit",
    "WishlistItem",
]

# An ODOS delivery follows its order (D16): see app/services/delivery_order_sync.
from app.services.delivery_order_sync import install as _install_delivery_order_sync  # noqa: E402

_install_delivery_order_sync()

# Delivery events over /api/ws, published after commit (delivery stage 2).
from app.services.delivery_realtime import install as _install_delivery_realtime  # noqa: E402

_install_delivery_realtime()

# Every committed store change clears that store's caches (UX-029, D19).
from app.core.cache import install_store_cache_invalidation  # noqa: E402

install_store_cache_invalidation()
from app.models.email_outbox import OutboxEmail  # noqa: E402,F401
from app.models.support_email import (  # noqa: E402,F401
    SupportEmailAttachment,
    SupportEmailMessage,
    SupportEmailThread,
    SupportMailboxFolder,
)
