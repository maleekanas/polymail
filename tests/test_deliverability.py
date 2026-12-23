from polymail.deliverability import DnsAnswer, check_addresses, check_domain, classify_bounce, content_report


class FakeResolver:
    def __init__(self, records):
        self.records = records

    def query(self, name, rtype):
        value = self.records.get((name.rstrip(".").lower(), rtype))
        if value == "nxdomain":
            return DnsAnswer("nxdomain")
        return DnsAnswer("ok", list(value or []))

    def txt(self, name):
        return self.query(name, "TXT")


def test_bounce_classification():
    assert classify_bounce(550, "5.1.1 no such user") == "hard"
    assert classify_bounce(451, "try later") == "soft"
    assert classify_bounce(250, "ok") == ""
    assert classify_bounce(554, "5.7.1 message rejected as spam") == "block"


def test_address_verdicts():
    resolver = FakeResolver({
        ("good.example", "MX"): ["10 mx.good.example."],
        ("gone.example", "MX"): "nxdomain",
    })
    results = {r["email"]: r for r in check_addresses(
        ["ana@good.example", "bob@gone.example", "carl@gmial.com"], resolver)}
    assert results["ana@good.example"]["verdict"] == "ok"
    assert results["bob@gone.example"]["verdict"] == "undeliverable"
    assert results["carl@gmial.com"]["suggestion"] == "carl@gmail.com"


def test_domain_check_flags_missing_dmarc():
    resolver = FakeResolver({
        ("us.example", "TXT"): ["v=spf1 include:_spf.google.com ~all"],
        ("us.example", "MX"): ["10 mx.us.example."],
    })
    report = check_domain("sam@us.example", resolver=resolver)
    statuses = {c["id"]: c["status"] for c in report["checks"]}
    assert statuses["dmarc"] == "fail"
    assert 0 <= report["score"] < 100


def test_content_report_requires_unsubscribe():
    report = content_report("Hello", "", "<p>Hi there</p>", "Hi there")
    assert any("unsubscribe" in i["message"].lower() for i in report["issues"])
