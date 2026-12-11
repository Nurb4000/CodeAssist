from codeassist.tools.security import check_web_domain_policy


class _Cfg:
    class tools:
        web_domain_policy = "allow_all"
        allowed_web_domains = []


def test_allow_all():
    cfg = _Cfg()
    cfg.tools.web_domain_policy = "allow_all"
    ok, reason = check_web_domain_policy("https://example.com", config=cfg)
    assert ok and reason == ""


def test_allowlist_blocks_unknown():
    cfg = _Cfg()
    cfg.tools.web_domain_policy = "allowlist"
    cfg.tools.allowed_web_domains = ["example.com"]
    ok, reason = check_web_domain_policy("https://evil.test/x", config=cfg)
    assert not ok
    assert "not in [tools].allowed_web_domains" in reason


def test_allowlist_allows_suffix():
    cfg = _Cfg()
    cfg.tools.web_domain_policy = "allowlist"
    cfg.tools.allowed_web_domains = [".example.com"]
    ok, _ = check_web_domain_policy("https://sub.example.com/x", config=cfg)
    assert ok


def test_confirm_new_allows_at_tool_level():
    # confirm_new is enforced by the agent (prompt before first contact), not by
    # hard-blocking the tool, so the tool-level check permits unapproved domains.
    cfg = _Cfg()
    cfg.tools.web_domain_policy = "confirm_new"
    cfg.tools.allowed_web_domains = ["good.example"]
    ok, reason = check_web_domain_policy("https://other.example", config=cfg)
    assert ok
