"""In-memory replay of confirmed V1 intake and quotation incidents, never invoking the model."""
from collections import Counter
from copy import deepcopy
from sqlalchemy import select

from test_intro import verify


ENTRIES = (17449, 17458, 17467, 17476, 17721, 17724, 17746, 17764, 17834, 18011, 18055,
           18065, 18067, 18277, 18290, 18363, 18394, 18648, 18788, 18830, 18912, 19077,
           19085, 17736, 18557, 18950, 18896)
PRICES = {17737:'recommend', 18559:'paused', 18951:'paused'}


def verify_intro_runs(db, bundle, service, original):
    from app.automation_models import AutomationRun
    ids = (*ENTRIES, *PRICES)
    assert len(set(ids)) == len(ids) == 30
    entry_counts, media = Counter(), Counter()
    interruptions = {}
    for run_id in ids:
        snapshot, decision = original(run_id)
        trace = db.scalar(select(AutomationRun.trace).where(AutomationRun.id == run_id))
        assert trace and snapshot['event'] == 'customer_message', run_id
        try:
            result = verify(service, snapshot, decision, bundle, db, trace)
            if run_id in ENTRIES:
                assert result['mode'] == ('prepared' if run_id == 18896 else 'configured')
                assert result['completed'] and result['wait_seconds'] == 30
                entry_counts[result['mode']] += 1
                media[result['assets']] += 1
                continue
            assert result['mode'] == PRICES[run_id]
            assert result['completed'] == (result['mode'] == 'paused')
            interruptions[str(run_id)] = result
            if run_id == 18951:
                # Same real customer input, simulated explicit action to test the combined response.
                explicit = {**deepcopy(decision), 'answer_before_introduction':True}
                combined = verify(service, snapshot, explicit, bundle, db, trace)
                assert combined['mode'] == 'combined' and combined['completed']
                assert combined['quote_parts'] == result['quote_parts']
                assert combined['assets'] == result['assets']
                interruptions['18951_explicit_simulation'] = combined
        except Exception as exc:
            raise AssertionError(f'ali intro playback failed on run {run_id}') from exc
    assert entry_counts == {'configured':26, 'prepared':1}
    return {'intake_runs':dict(entry_counts), 'intake_assets_histogram':dict(media), 'wait_seconds':30,
            'price_runs':interruptions, 'historical_runs':len(ids), 'outbound':0}
