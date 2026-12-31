from dooers.agents.server.server import analytics_webhook_url


def test_defaults_to_the_v2_path_on_the_agents_core():
    assert analytics_webhook_url(None, "https://api.dooers.ai") == "https://api.dooers.ai/api/v2/webhooks/analytics"


def test_follows_a_dev_core_and_trims_the_slash():
    assert analytics_webhook_url("", "https://api.dev.dooers.ai/") == "https://api.dev.dooers.ai/api/v2/webhooks/analytics"


def test_an_explicit_url_wins():
    assert analytics_webhook_url(" https://example.test/hook ", "https://api.dooers.ai") == "https://example.test/hook"
