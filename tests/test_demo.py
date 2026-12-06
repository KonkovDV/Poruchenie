from poruchenie.__main__ import main
from poruchenie.demo import Stand, run_demo, run_purchase


def test_demo_goes_from_cart_to_receipt() -> None:
    lines: list[str] = []
    assert run_demo(lines.append) == 0
    text = "\n".join(lines)
    for tool in ("create_payment", "get_payment", "get_receipts"):
        assert f"MCP → {tool}(" in text
    assert "Сумма платежа = итог поручения = сумма чека" in text
    assert "цепочка и HMAC — целы" in text
    assert "Платёж в журнале: intent → sent → ok" in text


def test_paid_is_said_only_after_receipt_registered() -> None:
    lines: list[str] = []
    run_demo(lines.append)
    paid = next(i for i, line in enumerate(lines) if "Покупателю: «Оплачено" in line)
    registered = next(i for i, line in enumerate(lines) if "чек: succeeded" in line)
    assert registered < paid
    assert not any("Оплачено" in line for line in lines[:registered] if "«Оплачено»" not in line)


def test_lost_answer_is_found_and_the_purchase_goes_on() -> None:
    lines: list[str] = []
    assert run_demo(lines.append, lose_answer=True) == 0
    text = "\n".join(lines)
    assert text.count("MCP → create_payment(") == 1
    assert "Повторно не отправляем" in text
    assert "Второго платежа нет." in text
    assert "Платёж в журнале: intent → sent → unknown → ok" in text
    assert "Покупателю: «Оплачено" in text


def test_lost_answer_leaves_one_payment_on_the_server() -> None:
    stand = Stand(lambda _: None, lose_answer=True)
    assert run_purchase(stand) == 0
    listing = stand.client.call("get_payments", {})
    items = (listing.result or {}).get("items") or []
    assert [row["status"] for row in items] == ["succeeded"]
    (operation,) = next(iter(stand.ledger.operations.values()))
    assert (operation.state, operation.object_id) == ("ok", items[0]["id"])


def test_demo_command() -> None:
    assert main(["demo"]) == 0
    assert main(["demo", "--lose-answer"]) == 0
    assert main(["demo", "--live", "--lose-answer"]) == 2
