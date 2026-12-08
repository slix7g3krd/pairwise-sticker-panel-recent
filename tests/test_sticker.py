import pytest
import mobile.sticker as mod

CASES = [
    ("stk_recent_order", (1,)),
    ("stk_favorite_page", (1,)),
    ("stk_longpress_gesture", (1,)),
    ("stk_alpha_edge", (1,)),
    ("stk_bubble_size", (1,)),
    ("stk_delete_confirm", (1,)),
    ("load_sticker", (1,)),
    ("build_sticker", (1,)),
    ("render_sticker", (1,)),
    ("validate_sticker", (1,)),
    ("metrics_sticker", (1,)),
    ("audit_sticker", (1,)),
    ("fallback_sticker", (1,)),
    ("determinism_sticker", (1,)),
    ("replay_sticker", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
