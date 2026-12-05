import pytest

from poruchenie.links import is_payment_link, payment_link_problem


@pytest.mark.parametrize(
    "url",
    [
        "https://yoomoney.ru/checkout/payments/v2/contract?orderId=00000001-000f-5001-9000-000000000001",
        "https://yookassa.ru/my/i/aaaa/l",
        "https://checkout.yoomoney.ru/x",
    ],
)
def test_yookassa_and_yoomoney_links_pass(url: str) -> None:
    assert is_payment_link(url)


@pytest.mark.parametrize(
    ("url", "why"),
    [
        (None, "не прислал"),
        ("", "не прислал"),
        ("http://yoomoney.ru/checkout", "не https"),
        ("https://yoomoney.ru.evil.example/checkout", "evil.example"),
        ("https://yoomoney.ru@evil.example/checkout", "логин"),
        ("https://evil.example/yoomoney.ru", "evil.example"),
        ("https://notyoomoney.ru/checkout", "notyoomoney.ru"),
        ("https://yoomoney.ru:8443/checkout", "порт"),
    ],
)
def test_foreign_or_masked_links_are_refused(url: object, why: str) -> None:
    problem = payment_link_problem(url)
    assert problem is not None
    assert why in problem
