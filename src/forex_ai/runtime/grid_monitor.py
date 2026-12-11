"""Conservative basket protection from bound broker evidence, 2026-11-07 02:00."""
from decimal import Decimal
from datetime import timezone

from forex_ai.journal.db import session, log_audit_event
from forex_ai.journal.grid_baskets import GridBasketLedger
from forex_ai.journal.integration_repository import SQLiteIntentRepository


def close_requested_baskets(db_path, *, cohort, close_intent):
    """Dispatch only journal-owned protected exposure through guarded close."""
    with session(db_path) as con:
        rows = con.execute('SELECT r.candidate_id FROM grid_reservations_v1 r '
                           'JOIN grid_baskets_v1 b ON b.basket_id=r.basket_id '
                           'JOIN grid_basket_lifecycle_v1 l ON l.basket_id=b.basket_id '
                           "WHERE b.cohort=? AND l.state='CLOSING'", (cohort,)).fetchall()
    candidates = {row[0] for row in rows}
    for intent in SQLiteIntentRepository(db_path).all():
        if (intent.candidate_id in candidates and intent.broker_position_ticket is not None
                and intent.state.value in ('PROTECTION_VERIFIED', 'RECONCILED')):
            close_intent(intent)


def assess_baskets(db_path, outcome, *, now_utc):
    """Fence unknown exposure; never infer missing fees or ownership as zero."""
    broker = outcome.broker_state
    if broker is None:
        return {}
    ledger = GridBasketLedger(db_path)
    results = {}
    fresh = 0 <= (now_utc.astimezone(timezone.utc) - broker.reconciled_at_utc).total_seconds() <= 5
    raw_account = getattr(outcome, 'raw_account', None)
    identity_matches = isinstance(raw_account, dict) and tuple(raw_account.get(k) for k in
        ('login', 'server', 'currency')) == (broker.account.login, broker.account.server, broker.account.currency)
    if fresh and identity_matches:
        recovered=ledger.recover_expired_provisional(broker.account.identity_fingerprint,now_utc=now_utc)
        if recovered:
            log_audit_event(db_path,event_type='GRID_UNSENT_PROVISIONAL_RECOVERED',source='grid_monitor',
                payload={'candidate_count':len(recovered),'reason':'EXPIRED_NO_DISPATCH_IDENTITY'})
    with session(db_path) as con:
        baskets=con.execute("SELECT b.basket_id FROM grid_baskets_v1 b LEFT JOIN grid_basket_lifecycle_v1 l "
            "ON l.basket_id=b.basket_id WHERE b.cohort=? AND COALESCE(l.state,'OPEN')!='CLOSED'",
            (broker.account.identity_fingerprint,)).fetchall()
    for (basket_id,) in baskets:
        with session(db_path) as con:
            members = con.execute('SELECT r.candidate_id,i.state,i.broker_position_ticket,i.symbol '
                                  'FROM grid_reservations_v1 r LEFT JOIN order_intents_v1 i '
                                  'ON i.candidate_id=r.candidate_id WHERE r.basket_id=?',
                                  (basket_id,)).fetchall()
        # Value only complete raw history with unambiguous broker identities.
        valid = fresh and identity_matches and bool(members) and outcome.history_window is not None
        tickets = {row[2] for row in members if row[2] is not None}
        valid = valid and all(row[1] is not None and row[2] is not None for row in members)
        deals = [d for d in outcome.raw_deals if d.get('position_id') in tickets]
        positions = [p for p in outcome.raw_positions if p.get('ticket') in tickets]
        owned_symbols = {row[2]: row[3] for row in members if row[2] is not None}
        valid = valid and all(d.get('symbol') == owned_symbols.get(d.get('position_id')) for d in deals)
        valid = valid and all(p.get('symbol') == owned_symbols.get(p.get('ticket')) for p in positions)
        for rows, source in ((deals, outcome.raw_deals), (positions, outcome.raw_positions)):
            identities = {row.get('ticket') for row in rows}
            matching = [row for row in source if row.get('ticket') in identities]
            unique = {row.get('ticket'): row for row in matching}
            valid = valid and all(isinstance(ticket, int) and not isinstance(ticket, bool)
                                  and ticket > 0 for ticket in identities)
            valid = valid and all(unique[row.get('ticket')] == row for row in matching)
            rows[:] = list({row.get('ticket'): row for row in rows}.values())
        valid = valid and bool(deals)
        # An absent open position is not a proven closed lifecycle. Require
        # reconciliation before using zero floating PnL for that member.
        present = {p.get('ticket') for p in positions}
        valid = valid and all(row[1] in ('CLOSED', 'REJECTED', 'CANCELLED') or row[2] in present
                              for row in members)
        valid = valid and all(all(d.get(k) is not None for k in ('profit', 'commission', 'swap', 'fee')) for d in deals)
        valid = valid and all(all(p.get(k) is not None for k in ('profit', 'swap')) for p in positions)
        try:
            realized = sum((Decimal(str(d['profit'])) for d in deals), Decimal('0')) if valid else None
            floating = sum((Decimal(str(p['profit'])) for p in positions), Decimal('0')) if valid else None
            costs = (sum((Decimal(str(d[k])) for d in deals for k in ('commission', 'swap', 'fee')), Decimal('0'))
                     + sum((Decimal(str(p['swap'])) for p in positions), Decimal('0'))) if valid else None
        except (ValueError, ArithmeticError, TypeError):
            realized = floating = costs = None
        status = ledger.assess_loss(basket_id, realized=realized, floating=floating, costs=costs, fresh=fresh)
        results[basket_id] = status
        log_audit_event(db_path, event_type='GRID_BASKET_PROTECTION', source='grid_monitor',
                        entity_id=basket_id, payload={'status': status, 'fresh': fresh})
    return results
