# Правила денег и тесты

«Поручение» двигает чужие деньги, поэтому каждое правило ниже закреплено тестом. Главные пять — в [README](../README.md#почему-агенту-можно-доверить-кассу), правила безопасности и известные ограничения — в [SECURITY.md](../SECURITY.md). Ссылки на тесты сверяет `tests/test_docs.py`: если тест переименуют или удалят, проверка упадёт.

## Сумма, скидка и чек

| Правило | Тест |
|---|---|
| Сумма чека равна итогу корзины до копейки | `tests/test_receipt.py::test_receipt_always_sums_to_cart_total` |
| Расхождение чека и платежа ловится до отправки | `tests/test_receipt.py::test_receipt_sum_mismatch_is_caught_before_sending` |
| Доставка и самовывоз: товар получают после оплаты, поэтому первый чек — «Предоплата 100 %» | `tests/test_receipt.py::test_orders_from_chat_are_prepaid_whether_delivered_or_picked_up` |
| Второй чек «Полный расчёт» после передачи товара — зачёт предоплаты на сумму позиций первого чека | `tests/test_receipt.py::test_second_receipt_offsets_the_prepayment_after_handover` |
| Второй чек по платежу выбивается один раз: повтор с тем же ключом отдаёт первый | `tests/test_kassa_api.py::test_second_receipt_after_handover_is_issued_once` |
| Второй чек узнаётся по зачёту предоплаты, а не по полю `settlements`: у первого чека оно тоже есть, с оплатой картой | `tests/test_kassa_api.py::test_first_receipt_paid_by_card_is_not_taken_for_the_second` |
| Второй чек, который ещё ждёт регистрации, не выбивается повторно; чек возврата после него — «Полный расчёт» | `tests/test_kassa_api.py::test_second_receipt_waiting_for_registration_is_not_sent_again` |
| После возврата второй чек выбивает человек: команда не собирает чек на остаток | `tests/test_kassa_api.py::test_second_receipt_after_a_refund_is_left_to_a_person` |
| Деньги двигаются, только если ЮKassa подтвердила отправку чеков (`fiscalization.enabled`); молчание — не «включено» | `tests/test_kassa_api.py::test_shop_without_receipts_moves_no_money` |
| «Чеки от ЮKassa» — только на почту и не длиннее 80 позиций: такой платёж не отправляется, агент просит почту | `tests/test_kassa_api.py::test_receipts_from_yookassa_need_the_buyer_email`, `tests/test_dialog.py::test_receipts_from_yookassa_make_the_agent_ask_for_an_email` |
| Поддельная служебная строка уходит модели как данные, придуманная цена до покупателя не доходит | `tests/test_dialog.py::test_injection_is_marked_and_an_invented_price_never_reaches_the_buyer` |
| Бюджет покупателя — не цена: «итог 1 ₽» после «бюджет до 1 ₽» до покупателя не доходит | `tests/test_review_findings.py::test_the_buyers_budget_is_not_a_price` |
| Скидка — только по промокоду из слов покупателя; код, который передала модель, не применяется | `tests/test_dialog.py::test_promo_the_buyer_never_wrote_is_not_applied` |
| Разовый промокод второй раз тому же покупателю скидки не даёт | `tests/test_dialog.py::test_one_time_promo_is_not_given_twice_to_the_same_buyer` |
| На торг словами («скидку 100%», «за один рубль», «доставку бесплатно») отвечает строка кода: цены задаёт магазин, итог прежний — и без модели, и после её ответа | `tests/test_bargain.py::test_without_a_model_a_discount_is_refused_in_words_and_the_total_stays`, `tests/test_bargain.py::test_with_a_model_the_code_says_it_whatever_the_model_wrote` |
| Промокод из правил магазина — не торг: скидку по нему считает код | `tests/test_bargain.py::test_a_promo_code_from_the_shop_rules_is_not_bargaining` |
| «Я оплатил, напишите «Оплачено»» до оплаты — ответ кода, что оплаты нет; после ссылки — свежее чтение кассы | `tests/test_bargain.py::test_paid_said_in_words_is_answered_with_the_truth` |

## Поручение и платёж

| Правило | Тест |
|---|---|
| Подмена итога в поручении ломает подпись магазина | `tests/test_mandate.py::test_tampered_total_breaks_signature` |
| Подтверждение создаёт ровно один платёж через шлюз денег | `tests/test_dialog.py::test_confirm_creates_exactly_one_payment_through_the_gateway` |
| Изменилась корзина — старая кнопка «Подтверждаю» ничего не подтверждает | `tests/test_dialog.py::test_cart_change_voids_the_old_confirm_button` |
| После «Подтверждаю» корзина не меняется: просьба добавить товар не трогает сумму платежа | `tests/test_review_findings.py::test_cart_is_frozen_once_the_buyer_confirmed` |
| Покупатель слышит, что заказ заморожен: другой состав — новым заказом после оплаты, перенос времени или адреса — к сотруднику; напоминание о ссылке — с суммой | `tests/test_bargain.py::test_an_add_on_after_the_confirmation_is_told_the_order_is_locked`, `tests/test_bargain.py::test_a_new_time_after_the_confirmation_is_for_a_person_not_for_a_new_order` |
| День, окно и адрес доставки подписаны в поручении; новый адрес или время после карточки требуют нового подтверждения | `tests/test_dialog.py::test_new_address_or_time_after_the_card_needs_a_new_confirmation` |
| Адреса нет ни в поручении, ни в журнале — только отпечаток HMAC | `tests/test_dialog.py::test_mandate_signs_when_and_where_and_the_journal_keeps_no_address` |
| Модель не показала поручение — карточку показывает код, когда заказ собран | `tests/test_dialog.py::test_model_that_forgets_propose_order_still_brings_the_buyer_to_the_button` |

## Остаток товара

| Правило | Тест |
|---|---|
| Последний букет держится под один платёж: второй покупатель слышит «товар разобрали», платежа у него нет | `tests/test_stock.py::test_the_last_bouquet_is_held_for_one_payment_only`, `tests/test_stock.py::test_two_buyers_on_the_last_bouquet_only_one_gets_a_payment`, `tests/test_telegram.py::test_the_last_bouquet_goes_to_the_first_confirm_in_telegram` |
| Резерв ставится по «Подтверждаю», до платежа, и другим покупателям товар больше не предлагается | `tests/test_stock.py::test_the_held_bouquet_is_not_offered_to_the_next_buyer` |
| Резерв держится не меньше, чем ссылка принимает деньги; отказ кассы и закрытая ЮKassa ссылка его снимают | `tests/test_stock.py::test_an_unpaid_hold_ends_no_sooner_than_the_link_can_take_money`, `tests/test_stock.py::test_a_refused_payment_releases_the_bouquet`, `tests/test_stock.py::test_a_closed_link_gives_the_bouquet_to_the_next_buyer` |
| Деньги превращают резерв в продажу, и продажа переживает срок ссылки | `tests/test_stock.py::test_money_turns_the_hold_into_a_sale_that_outlives_the_link` |
| Деньги без товара — «оплачено, выдать нельзя»: продажа не пишется, владелец получает тревогу, бот деньги не возвращает | `tests/test_stock.py::test_money_after_the_goods_left_is_short_and_sells_nothing`, `tests/test_stock.py::test_money_without_goods_goes_to_the_owner_and_nothing_is_refunded` |
| Владелец уменьшил остаток — товар достаётся тому, кто заплатил раньше | `tests/test_stock.py::test_when_the_owner_cuts_the_stock_the_goods_go_to_who_paid_first` |
| Новое число в каталоге — новый отсчёт продаж; то же число снова верно после `/restock` | `tests/test_stock.py::test_a_new_owner_number_starts_a_new_count`, `tests/test_stock.py::test_restock_says_the_same_number_is_true_again` |
| Резервы и продажи пишутся в журнал до действия и после перезапуска те же; записи `stock.*` пишет только резерв, а испорченная запись останавливает деньги | `tests/test_stock.py::test_holds_and_sales_survive_a_restart`, `tests/test_stock.py::test_only_the_stock_book_writes_its_records`, `tests/test_stock.py::test_a_broken_stock_record_stops_the_money` |
| На сотнях заказов со сбоями сверх остатка не продано ничего, а сверка ловит лишнюю продажу | `tests/test_chaos.py::test_chaos_leaves_no_extra_money`, `tests/test_chaos.py::test_reconcile_catches_a_sale_beyond_the_count` |

## Один платёж при любых сбоях

| Правило | Тест |
|---|---|
| Денежный вызов не повторяется после сбоя сервера | `tests/test_mcp.py::test_money_is_never_retried_after_502` |
| Неизвестный исход денежного вызова ведёт к поиску, а не к повтору | `tests/test_mcp_errors.py::test_unknown_outcome_read_retries_money_waits_for_search` |
| Потерянный ответ ведёт к поиску по списку, второй платёж не создаётся | `tests/test_gateway.py::test_lost_payment_answer_is_found_not_resent` |
| Одна найденная операция в неполном списке — не доказательство: список читается снова, после окна задержки решает владелец | `tests/test_gateway.py::test_one_candidate_in_an_incomplete_list_is_not_proof` |
| Пока исход денежной операции неизвестен, новых денег по заказу нет | `tests/test_gateway.py::test_no_new_money_while_an_operation_is_open_or_unknown` |
| Новая ссылка на тот же заказ — только после того, как ЮKassa закрыла прежнюю: до отмены старая ссылка ещё принимает деньги, и двух оплат одного заказа не бывает | `tests/test_dialog.py::test_same_order_comes_back_only_after_the_kassa_closed_the_old_link`, `tests/test_watch.py::test_money_in_the_last_minutes_of_a_link_is_an_ordinary_payment`, `tests/test_telegram.py::test_closed_link_brings_the_same_order_back_and_the_new_link_is_paid` |
| Пока исход платежа покупателя не ясен, второго платежа ему нет и по другому заказу, в том числе после перезапуска; другим покупателям и возвратам это не мешает | `tests/test_gateway.py::test_an_unclear_payment_blocks_a_new_payment_of_the_same_buyer_only`, `tests/test_ledger_journal.py::test_buyer_barrier_survives_a_restart`, `tests/test_dialog.py::test_second_order_of_a_buyer_waits_until_the_first_payment_is_clear` |
| Платёж и возврат идут через один шлюз, вызов уходит один раз при любом исходе | `tests/test_gateway.py::test_send_never_resends_a_lost_payment` |
| Через API потерянный ответ разрешается повтором с тем же ключом идемпотентности | `tests/test_kassa_api.py::test_lost_answer_is_settled_by_a_retry_with_the_same_key` |
| Намерение и отметка «отправлено» лежат на диске до денежного вызова | `tests/test_ledger_journal.py::test_intent_and_sent_are_on_disk_before_the_money_call` |
| После перезапуска возврат находит поиск, второго возврата нет | `tests/test_ledger_journal.py::test_restart_after_sending_finds_the_refund_and_never_sends_it_twice` |
| Подправленный журнал денежных операций останавливает деньги | `tests/test_ledger_journal.py::test_tampered_journal_stops_money` |
| Файл журнала ведёт один процесс: второй получает отказ с номером первого и денег не двигает | `tests/test_journal_lock.py::test_second_process_gets_a_clear_refusal_and_moves_no_money` |
| Закрытый журнал отпускает блокировку; `journal verify` читает чужой журнал без блокировки и не пишет | `tests/test_journal_lock.py::test_second_open_of_a_journal_file_is_refused_until_the_first_closes`, `tests/test_journal_lock.py::test_verify_reads_a_journal_another_process_holds_and_writes_nothing` |
| Без `fcntl` журнал в файле для денег не открывается | `tests/test_journal_lock.py::test_without_fcntl_a_file_journal_is_not_opened_for_money` |
| Первая денежная операция привязывает журнал к магазину, `account_id` и `test` из `GET /me` | `tests/test_journal_lock.py::test_first_money_binds_the_journal_to_the_shop_account_and_mode` |
| Журнал одной кассы не двигает денег другой: тестовый журнал — боевых, боевой — тестовых | `tests/test_journal_lock.py::test_journal_of_one_kassa_moves_no_money_of_another` |
| Ключ другой кассы останавливает деньги, а чтения и карточка заказа работают | `tests/test_journal_lock.py::test_live_key_on_a_test_journal_stops_money_but_reads_work`, `tests/test_journal_lock.py::test_demo_with_a_journal_of_another_kassa_stops_before_the_purchase` |
| Сбои сети и падения процесса на сотнях заказов не дают ни лишнего платежа, ни лишнего возврата | `tests/test_chaos.py::test_chaos_leaves_no_extra_money` |
| Сверка с кабинетом ловит повторно отправленный платёж | `tests/test_chaos.py::test_reconcile_catches_a_resent_payment` |
| Изменилась схема денежного инструмента — деньги стоят до решения человека | `tests/test_mcp.py::test_changed_money_tool_stops_money_until_a_person_confirms` |

## Возврат

| Правило | Тест |
|---|---|
| Сумму возврата считает код по позициям заказа; другая сумма отклоняется | `tests/test_refund.py::test_amount_proposed_by_the_model_or_chat_is_rejected` |
| Вернуть больше остатка нельзя, даже после возврата из кабинета | `tests/test_refund.py::test_refund_made_in_the_cabinet_lowers_what_is_left` |
| Потерянный ответ на возврат находится поиском, второе нажатие «Вернуть» получает отказ | `tests/test_refund.py::test_lost_refund_answer_is_found_by_search_and_second_press_is_refused` |
| Отказ сервера освобождает заказ, возврат не уходит дважды | `tests/test_refund.py::test_server_refusal_frees_the_order_and_sends_nothing_twice` |
| Одобрение привязано к заказу, платежу, сумме, позициям, признаку расчёта и уже возвращённому; номер и отпечаток одобрения — в намерении возврата | `tests/test_refund_approval.py::test_approval_binds_order_payment_amount_positions_mode_and_refunded` |
| Одобрение другого возврата или заказа, а также данное до нового возврата или передачи товара, — `APPROVAL_STALE`, денег нет, отказ в журнале | `tests/test_refund_approval.py::test_approval_for_another_amount_or_positions_is_stale`, `tests/test_refund_approval.py::test_approval_goes_stale_when_refunds_change_after_it`, `tests/test_refund_approval.py::test_approval_goes_stale_when_goods_are_handed_over` |
| Одобрение живёт `approval_minutes` (15 мин) по правилам магазина, дописанный срок не продлевает его | `tests/test_refund_approval.py::test_expired_approval_moves_no_money` |
| Одно одобрение — один возврат, даже если ЮKassa первый отклонила | `tests/test_refund_approval.py::test_used_approval_moves_no_money_twice` |
| Одобрение без отпечатка, срока или номера денег не двигает | `tests/test_refund_approval.py::test_unbound_approval_moves_no_money` |
| С порога `second_approver_from` и привязанное одобрение дают два разных человека | `tests/test_refund_approval.py::test_bound_approval_still_needs_two_different_people_from_the_threshold` |
| Суточные потолки возвратов агента: штуки и рубли на магазин, штуки на покупателя; сверх — кабинет ЮKassa | `tests/test_refund_approval.py::test_daily_count_cap_refuses_and_sends_the_owner_to_the_cabinet`, `tests/test_refund_approval.py::test_daily_total_cap_counts_rubles_of_the_shop_day`, `tests/test_refund_approval.py::test_daily_cap_per_buyer_counts_that_buyer_only` |
| Возврат с неизвестным исходом тратит потолок, отклонённый — нет; день — по часам магазина и через перезапуск | `tests/test_refund_approval.py::test_refund_with_unknown_outcome_counts_as_spent_and_refused_one_does_not`, `tests/test_refund_approval.py::test_daily_caps_follow_the_shop_clock`, `tests/test_refund_approval.py::test_daily_caps_survive_a_restart_through_the_journal` |
| Просьба о возврате до оплаты — «возвращать нечего» со ссылкой на условия; деньги не двигаются, сотрудника не зовут | `tests/test_bargain.py::test_a_refund_before_payment_is_answered_not_ignored`, `tests/test_bargain.py::test_a_refund_while_the_link_is_unpaid_has_nothing_to_return` |
| Просьба вернуть оплаченное зовёт сотрудника: агент молчит и ничего не обещает, владелец видит просьбу в сводке | `tests/test_bargain.py::test_a_refund_of_a_paid_order_goes_to_a_person_and_the_owner_sees_why` |
| Потолки в `shop.yaml` магазин может только ужесточить; `check-shop` их показывает | `tests/test_shop.py::test_refund_caps_can_only_tighten_platform_limits`, `tests/test_cli.py::test_check_shop_shows_refund_approval_and_daily_caps` |

Правила возврата из `shop.yaml` — срок действия кнопки «Вернуть» и второй подтверждающий для крупных возвратов — тоже закреплены тестами (`tests/test_refund.py`).

## «Оплачено» и ссылки

| Правило | Тест |
|---|---|
| «Оплачено» — только после зарегистрированного чека | `tests/test_watch.py::test_paid_only_after_registered_receipt` |
| Чек не пришёл — тревога владельцу, а «Оплачено» покупатель не получает | `tests/test_watch.py::test_late_receipt_alerts_owner_once_and_never_says_paid` |
| «Не оплачено» — только по свежему чтению статуса | `tests/test_watch.py::test_unpaid_is_never_claimed_without_a_fresh_read` |
| Ссылка уходит покупателю, только если платёж у кассы совпал с поручением: номер, сумма в рублях, код поручения в описании, касса журнала | `tests/test_telegram.py::test_payment_unlike_the_mandate_gets_no_link_and_staff_hear_what_differs`, `tests/test_reconcile.py::test_payment_of_another_kassa_or_mode_is_caught_when_the_kassa_is_known` |
| Чек предоплаты несёт расчётную ставку НДС (22/122, 10/110, 5/105, 7/107), второй чек «Полный расчёт» и чек возврата после передачи — обычную. В каталоге и у доставки — только обычная ставка; код 4 (20%) с 2026 года, ЕНВД и пустые коды `check-shop` не примет | `tests/test_receipt.py::test_prepayment_receipt_carries_the_calculated_vat_rate_and_settlement_the_plain_one`, `tests/test_shop.py::test_tax_system_and_vat_rate_are_explicit_and_current` |
| «Оплачено» — только если чек прихода совпал с поручением: позиции, цены, количество, ставка НДС, признак и предмет расчёта, налогообложение, безналичная оплата на всю сумму | `tests/test_watch.py::test_receipt_that_differs_from_the_mandate_is_never_paid`, `tests/test_watch.py::test_receipt_fields_beyond_items_are_checked`, `tests/test_reconcile.py::test_receipt_differences_are_named` |
| Деньги по платежу без кода поручения — не оплата заказа: покупатель узнаёт, что оплату проверяет магазин, владелец — что не совпало | `tests/test_watch.py::test_money_on_a_payment_without_the_mandate_code_is_not_this_order` |
| Второй чек и чек возврата не подменяют чек прихода при сверке | `tests/test_watch.py::test_second_receipt_and_refund_receipt_do_not_hide_the_first` |
| Строки из ответа кассы владелец видит очищенными от управляющих и невидимых знаков и короткими | `tests/test_reconcile.py::test_strings_from_the_kassa_reach_the_owner_clean_and_short` |
| «Оплачено» приходит с полями проверки чека в приложении ФНС «Проверка чеков»: ФН, ФД, ФП, время, приход и сумма | `tests/test_watch.py::test_paid_message_carries_the_fields_for_the_tax_service_app` |
| Тестовая касса ЮKassa чек только имитирует: «Оплачено» и ответ о статусе говорят это прямо, без номеров для ФНС и без обещания письма | `tests/test_watch.py::test_a_test_kassa_paid_message_calls_the_receipt_an_imitation`, `tests/test_status.py::test_a_test_kassa_receipt_is_called_an_imitation_with_no_numbers_for_the_tax_service`, `tests/test_telegram.py::test_a_test_kassa_says_the_receipt_is_an_imitation` |
| «Где мой заказ?» и «пришлите чек» после ссылки — ответ кода по свежему чтению кассы и только по платежу этого покупателя | `tests/test_status.py::test_each_buyer_hears_only_about_their_own_payment` |
| В ответе на вопрос «Оплачено» — только с чеком прихода, совпавшим с поручением; вместе с ним — данные чека (ФН, ФД, ФП) | `tests/test_status.py::test_paid_answer_carries_the_receipt_data_and_proves_the_receipt`, `tests/test_status.py::test_a_receipt_unlike_the_mandate_is_never_called_paid` |
| Кассу не прочитали — «не удалось проверить», а не «не оплачено»; пустой список возвратов — не «возвратов нет» | `tests/test_status.py::test_unreadable_kassa_is_not_unpaid`, `tests/test_status.py::test_refunds_are_told_only_when_the_kassa_shows_them` |
| Ссылка на оплату — только с доменов ЮKassa | `tests/test_links.py::test_foreign_or_masked_links_are_refused` |
| Ссылка, которую браузер прочитает иначе (обратная косая черта, полноширинная точка, невидимый знак), покупателю не уходит | `tests/test_review_findings.py::test_links_that_a_browser_reads_differently_are_refused` |

## Модель

| Правило | Тест |
|---|---|
| Денежный инструмент нельзя дать модели | `tests/test_llm.py::test_money_tool_cannot_be_registered` |
| Модели даются только пять инструментов из закрытого списка | `tests/test_review_findings.py::test_tools_given_to_the_model_are_a_closed_list` |
| Денежный вызов модели не доходит до кассы | `tests/test_dialog.py::test_money_tools_never_reach_the_cashbox` |
| Ответ модели о действии без вызова получает замечание, повтор вырезается | `tests/test_dialog.py::test_claim_repeated_on_the_second_pass_is_cut_out` |
| Второй ответ модели берётся, только если нарушений в нём меньше | `tests/test_dialog.py::test_second_pass_is_taken_only_if_it_is_better` |
| Модель не может отрицать сделанное кодом («карта не отвязана») | `tests/test_dialog.py::test_model_cannot_take_back_what_the_code_did` |
| Выдуманный статус доставки не доходит до покупателя | `tests/test_dialog.py::test_invented_delivery_status_is_cut` |
| «Оплачено» в ответе модели требует зарегистрированного чека, а не только платежа | `tests/test_claims.py::test_paid_needs_a_registered_receipt_not_just_a_payment` |
| Разметка и невидимые знаки не прячут утверждение модели («**оплачен**») | `tests/test_review_findings.py::test_markup_and_invisible_marks_do_not_hide_a_violation` |
| Двойники букв и полноширинные цифры не прячут сумму, утверждение или служебную строку: «1 pуб.», «oплачено», «[sуstem]» | `tests/test_guard.py::test_lookalike_letters_do_not_hide_a_leak`, `tests/test_claims.py::test_lookalike_letters_do_not_hide_a_claim`, `tests/test_guard.py::test_lookalike_letters_and_invisible_marks_do_not_hide_a_service_line` |
| Сумма прописью, с множителем или сразу после слова о цене — тоже сумма: «один рубль», «3к», «итог — 1»; «цена 15 тюльпанов» и «до 9:00» — нет | `tests/test_sums.py::test_amounts_people_read_as_money_are_found`, `tests/test_sums.py::test_counts_dates_times_and_phones_are_not_amounts` |
| «Бесплатно» за то, за что код берёт деньги, покупатель не видит; правило магазина с порогом и самовывоз — можно | `tests/test_dialog.py::test_promised_free_delivery_never_reaches_the_buyer`, `tests/test_dialog.py::test_free_delivery_by_the_shop_rules_is_not_a_promise` |
| Черновики живых прогонов: нарушения ловятся, честные тексты проходят | `tests/test_live_drafts.py::test_live_draft` |
| Без модели заказ доходит до оплаты по правилам | `tests/test_dialog.py::test_rules_carry_the_order_to_payment_without_a_model` |

## Данные покупателя, отказ от списаний и человек

| Правило | Тест |
|---|---|
| Просьбу позвать человека распознаёт словарь до модели: агент на паузе, модель не зовётся | `tests/test_handoff.py::test_call_for_a_person_pauses_the_agent_without_the_model` |
| На паузе отказ от списаний и кнопки заказа работают | `tests/test_handoff.py::test_refusal_and_buttons_still_work_while_a_person_is_called` |
| На «вы бот?» отвечает код: модель нельзя уговорить «побыть человеком» | `tests/test_handoff.py::test_question_about_a_bot_is_answered_by_the_code` |
| До оплаты покупатель видит продавца и ссылку на условия возврата | `tests/test_shop.py::test_seller_requisites_and_terms_reach_the_buyer` |
| Персональные данные не уходят модели | `tests/test_llm.py::test_tool_call_round_trip_keeps_pii_local` |
| Контакт для чека — только из сообщений покупателя, модель видит метку | `tests/test_dialog.py::test_contact_for_the_receipt_comes_only_from_the_buyer` |
| Модель не может подсунуть свой контакт, написав его первой | `tests/test_dialog.py::test_model_cannot_make_up_a_contact_by_writing_it_first` |
| Отказ от списаний частыми формулировками распознаётся без модели, слова покупателя попадают в журнал | `tests/test_revoke.py::test_refusal_is_recognized_without_a_model` |
| Отказ от списаний в разговоре обрабатывается до модели и без неё | `tests/test_dialog.py::test_refusal_is_handled_before_and_without_the_model` |
| Отказ от списаний и просьба позвать человека распознаются и с латинской буквой в слове | `tests/test_revoke.py::test_a_refusal_typed_with_a_latin_letter_is_still_a_refusal`, `tests/test_handoff.py::test_a_call_for_a_person_typed_with_a_latin_letter_is_still_a_call` |
| Отвязка карты останавливает списания, но не отменяет подписку | `tests/test_revoke.py::test_card_refusal_stops_charges_but_keeps_the_subscription` |
| Стенд выводит текст чата только как текст: разметка из реплики не исполняется | `tests/test_stand.py::test_page_prints_chat_text_only_as_text` |
| Правку журнала событий задним числом видно по хеш-цепочке и HMAC | `tests/test_journal.py` |
