import pytest
import mobile.coldstart as mod

CASES = [
    ("cst_splash_firstframe", (1,)),
    ("cst_deeplink_defer", (1,)),
    ("cst_token_singleflight", (1,)),
    ("cst_route_restore", (1,)),
    ("cst_visible_anchor", (1,)),
    ("cst_telemetry_dedup", (1,)),
    ("load_coldstart", (1,)),
    ("build_coldstart", (1,)),
    ("render_coldstart", (1,)),
    ("validate_coldstart", (1,)),
    ("metrics_coldstart", (1,)),
    ("audit_coldstart", (1,)),
    ("fallback_coldstart", (1,)),
    ("determinism_coldstart", (1,)),
    ("replay_coldstart", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
