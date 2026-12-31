# Path of the analytics webhook on Core. The URL is AGENT_CORE_BASE_URL + this path, so a
# runtime posts to the Core it was deployed for (prod or dev).
ANALYTICS_WEBHOOK_PATH = "/api/v2/webhooks/analytics"
ANALYTICS_BATCH_SIZE = 10
ANALYTICS_FLUSH_INTERVAL = 5.0  # seconds

# Platform defaults for OpenTelemetry (same abstraction style as analytics / WhatsApp).
# Creators should not need to set these; operators may override via env / AgentConfig.
AGENT_CORE_BASE_URL = "https://api.dooers.ai"
AGENT_OTEL_SERVICE_URL = "https://observability.dooers.ai"
OTEL_SERVICE_NAME = "dooers-agent"

# Legacy fallback URL for non-core opaque tokens only. Core-issued JWTs
# (dashboard + public-chat) are verified against AGENT_CORE_BASE_URL when set,
# otherwise against a known Dooers core (see auth_validation.KNOWN_CORE_ORIGINS).
AUTH_VALIDATION_URL: str | None = None
AUTH_VALIDATION_TIMEOUT = 5.0  # seconds

# Idle guest thread cleanup. Threads whose owner.user_id starts with "guest:"
# are deleted by a periodic background task when their most recent event is
# older than GUEST_THREAD_TTL_SECONDS. The task runs every
# GUEST_THREAD_CLEANUP_INTERVAL_SECONDS. Set the interval to 0 to disable.
GUEST_THREAD_TTL_SECONDS = 24 * 60 * 60  # 24 hours
GUEST_THREAD_CLEANUP_INTERVAL_SECONDS = 60 * 60  # 1 hour
