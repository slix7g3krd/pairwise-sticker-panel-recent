"""sticker 面板六项修复的行为测试（与 tests/test_sticker.py 的契约冒烟互补）。

运行：python -m pytest -q
所有断言基于 mobile/sticker.py 的 canonical 确定性演示数据。
"""

import json

import pytest

import mobile.sticker as mod

ALL = mod.ALL_ENTRIES


@pytest.fixture(scope="module")
def reports():
    return {name: getattr(mod, name)(1) for name in ALL}


# ---------------------------------------------------------------------------
# 0. 契约：15 个入口 f(1) 均为 ok dict、可 JSON 序列化；垃圾输入不抛异常
# ---------------------------------------------------------------------------

def test_all_entries_contract(reports):
    assert len(ALL) == 15
    for name in ALL:
        r = reports[name]
        assert isinstance(r, dict), name
        assert r.get("ok") is True, name
        json.dumps(r, ensure_ascii=False, default=str)  # 必须可序列化


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("junk", [
    (), (None,), ("garbage",), ([{"op": "weird"}, None, 123]),
    ({"x": [None, 1, object()], "value": object()},),
])
def test_entries_robust_to_junk(name, junk):
    fn = getattr(mod, name)
    result = fn(*junk) if isinstance(junk, tuple) else fn(junk)
    assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# 1. 最近按时间排序
# ---------------------------------------------------------------------------

def test_recent_order_canonical():
    r = mod.stk_recent_order(1)
    assert r["fix_verified"] is True
    assert r["fixed"]["ids"] == [
        "stk-wave-03", "stk-heart-02", "stk-fire-01", "stk-star-06", "stk-cat-07",
    ]
    assert r["fixed"]["sortedByTimeDesc"] is True
    assert r["fixed"]["deduped"] is True
    assert r["fixed"]["containsYesterdaySticker"] is True
    assert r["fixed"]["yesterdayStickerRank"] == 0
    # 旧实现：只读当天日期桶，第二天早上桶为空 -> 昨晚的挥手贴纸丢失。
    assert r["legacy"]["visibleIds"] == []
    assert r["legacy"]["containsYesterdaySticker"] is False
    assert r["legacy"]["crossDayEventsDropped"] == 5
    assert "stk-wave-03" in r["legacy"]["missingIds"]


def test_recent_survives_next_day_rollover():
    r = mod.stk_recent_order(1)
    probe = r["nextDayProbe"]
    assert probe["dayKey"] == "2026-12-10"
    assert probe["unchangedOrder"] is True
    assert probe["wavePresent"] is True
    assert probe["waveRank"] == 0
    assert probe["legacyStillEmpty"] is True


def test_recent_resend_moves_to_top_without_duplicate():
    r = mod.stk_recent_order(1)
    p = r["resendProbe"]
    assert p["movedToTop"] is True
    assert p["ids"][0] == "stk-heart-02"
    assert p["noDuplicate"] is True
    assert p["uniqueCount"] == 5


def test_recent_engine_sorts_and_dedupes():
    out = mod.recent_order([
        {"id": "a", "at": 1000}, {"id": "b", "at": 2000}, {"id": "a", "at": 3000},
    ])
    assert out["ids"] == ["a", "b"]
    assert out["count"] == 2 and out["uniqueCount"] == 2
    legacy = mod.legacy_recent_view(
        [{"id": "old", "at": mod._dt(2026, 12, 8, 21, 0)},
         {"id": "new", "at": mod._dt(2026, 12, 9, 7, 0)}],
        mod.CANONICAL_NOW_MS,
    )
    assert legacy["visibleIds"] == ["new"]
    assert "old" in legacy["missingIds"]


# ---------------------------------------------------------------------------
# 2. 收藏按分页加载
# ---------------------------------------------------------------------------

def test_favorite_pages_exact_batches():
    r = mod.stk_favorite_page(1)
    assert r["fix_verified"] is True
    pages = r["fixed"]["pages"]
    assert len(pages) == 4
    assert [p["ids"] for p in pages] == [
        [f"galaxy-{i:02d}" for i in range(1, 7)],
        [f"galaxy-{i:02d}" for i in range(7, 13)],
        [f"galaxy-{i:02d}" for i in range(13, 19)],
        [f"galaxy-{i:02d}" for i in range(19, 25)],
    ]
    assert [p["nextCursor"] for p in pages] == [
        "pack-galaxy:6", "pack-galaxy:12", "pack-galaxy:18", None,
    ]
    assert [p["hasMore"] for p in pages] == [True, True, True, False]
    assert r["fixed"]["allIds"] == [f"galaxy-{i:02d}" for i in range(1, 25)]
    assert r["fixed"]["loadedCount"] == 24 and r["fixed"]["allLoaded"] is True


def test_favorite_legacy_only_shows_six():
    r = mod.stk_favorite_page(1)
    assert r["legacy"]["shownIds"] == [f"galaxy-{i:02d}" for i in range(1, 7)]
    assert r["legacy"]["shownCount"] == 6
    assert r["legacy"]["unreachableCount"] == 18
    assert r["legacy"]["loadMoreAvailable"] is False
    assert len(r["legacy"]["unreachableIds"]) == 18


def test_favorite_page_size_and_merged_feed_probes():
    r = mod.stk_favorite_page(1)
    assert r["probes"]["pageSize10"]["pageSizes"] == [10, 10, 4]
    feed = r["probes"]["mergedFavoriteFeed"]
    assert feed["total"] == 31
    assert feed["pageSizes"] == [8, 8, 8, 7]
    assert feed["lastPageIds"] == [f"moji-{i:02d}" for i in range(1, 8)]
    assert feed["allLoaded"] is True


def test_pagination_boundaries_and_cursor():
    ids = [f"g-{i}" for i in range(24)]
    beyond = mod.paginate(ids, page=5, page_size=6)
    assert beyond["ids"] == [] and beyond["outOfRange"] is True and beyond["hasMore"] is False
    zero = mod.paginate(ids, page=1, page_size=0)
    assert zero["pageSize"] == mod.FAVORITE_PAGE_SIZE and len(zero["ids"]) == 6
    huge = mod.paginate(ids, page=1, page_size=999)
    assert len(huge["ids"]) == 24
    cursor_page = mod.paginate(ids, cursor="pack-galaxy:12", page_size=6)
    assert cursor_page["ids"] == [f"g-{i}" for i in range(12, 18)]
    junk_page = mod.paginate(ids, page="x", page_size="y")
    assert junk_page["page"] == 1 and junk_page["pageSize"] == 6


# ---------------------------------------------------------------------------
# 3. 长按按独立手势
# ---------------------------------------------------------------------------

def test_longpress_main_keeps_panel_open():
    r = mod.stk_longpress_gesture(1)
    assert r["fix_verified"] is True
    fixed = r["fixed"]
    assert fixed["panelStaysOpen"] is True
    assert fixed["closeCount"] == 0
    assert fixed["longpressFired"] is True
    assert fixed["longpressCount"] == 1
    assert fixed["deleteDialogOpened"] is True
    assert fixed["confirmPhase"] == "confirming"
    assert fixed["tapAfterLongpressSuppressed"] is True
    assert r["legacy"]["panelClosed"] is True
    assert r["legacy"]["closeCount"] == 1
    assert r["legacy"]["deleteDialogShown"] is False
    assert r["legacy"]["gestureSeparation"] is False


def test_longpress_probe_classifications():
    p = mod.stk_longpress_gesture(1)["probes"]
    assert p["quickTap"]["classification"] == "tap"
    assert p["quickTap"]["tapTargets"] == ["stk-ok-05"]
    assert p["quickTap"]["panelOpen"] is True
    assert p["moveExceedToleranceCancels"]["classification"] == "drag-cancel"
    assert p["moveExceedToleranceCancels"]["longpressFired"] is False
    assert p["moveExceedToleranceCancels"]["tapFired"] is False
    assert p["jitterWithinToleranceStillLongpress"]["classification"] == "longpress"
    assert p["releaseBeforeThresholdIsTap"]["classification"] == "tap"
    assert p["backdropStillClosesPanel"]["panelOpen"] is False
    assert p["backdropStillClosesPanel"]["closeCount"] == 1


def test_gesture_threshold_boundary():
    early = mod.recognize_sequence([
        {"type": "down", "t": 0, "x": 0, "y": 0},
        {"type": "tick", "t": 499},
        {"type": "up", "t": 499},
    ])
    assert early["classification"] == "tap"
    exact = mod.recognize_sequence([
        {"type": "down", "t": 0, "x": 0, "y": 0},
        {"type": "tick", "t": 500},
        {"type": "up", "t": 560},
    ])
    assert exact["classification"] == "longpress"
    assert exact["longpressFired"] is True


# ---------------------------------------------------------------------------
# 4. 底色按透明通道
# ---------------------------------------------------------------------------

def test_alpha_png_roundtrip_and_audit():
    r = mod.stk_alpha_edge(1)
    assert r["fix_verified"] is True
    asset = r["asset"]
    assert (asset["roundtripWidth"], asset["roundtripHeight"]) == (48, 48)
    assert asset["colorType"] == 6 and asset["hasAlpha"] is True
    dark = r["dark"]
    counts = dark["counts"]
    assert counts["opaqueCore"] == 973
    assert counts["antiAliasedEdge"] == 112
    assert counts["fullyTransparent"] == 1219
    assert counts["grayRingPixelsLegacy"] == 1331
    assert counts["grayRingPixelsFixed"] == 0
    assert dark["corner"]["legacyRgb"] == [229, 229, 234]
    assert dark["corner"]["fixedRgb"] == [28, 28, 30]
    assert dark["legacyCornerShowsGrayBacking"] is True
    assert dark["fixedCornerMatchesThemeSurface"] is True
    assert dark["grayRingVisibleLegacy"] is True
    assert dark["grayRingVisibleFixed"] is False
    assert r["light"]["corner"]["fixedRgb"] == [255, 255, 255]
    assert r["cssEvidence"]["transparentBackground"] is True
    assert r["cssEvidence"]["noGrayBorder"] is True
    assert r["cssEvidence"]["legacyHasGrayBacking"] is True
    assert r["fixedCellStyleDark"]["backgroundColor"] == "transparent"


def test_png_codec_pixel_exact_roundtrip():
    rgba = bytes([255, 0, 0, 255, 0, 255, 0, 128])  # 2x1 RGBA
    png = mod.encode_png_rgba(2, 1, rgba)
    info = mod.decode_png(png)
    assert info["width"] == 2 and info["height"] == 1 and info["colorType"] == 6
    assert info["rgba"] == rgba


# ---------------------------------------------------------------------------
# 5. 尺寸按气泡约束
# ---------------------------------------------------------------------------

def test_bubble_size_canonical_cases():
    r = mod.stk_bubble_size(1)
    assert r["fix_verified"] is True
    by_key = {c["key"]: c for c in r["cases"]}
    assert (by_key["paste-wide"]["fixed"]["width"],
            by_key["paste-wide"]["fixed"]["height"],
            by_key["paste-wide"]["fixed"]["constrainedBy"]) == (240, 160, "width")
    assert by_key["paste-wide"]["legacy"]["overflowX"] == 2760
    assert (by_key["paste-tall"]["fixed"]["width"],
            by_key["paste-tall"]["fixed"]["height"],
            by_key["paste-tall"]["fixed"]["constrainedBy"]) == (60, 200, "height")
    assert by_key["paste-tall"]["legacy"]["overflowY"] == 2800
    assert (by_key["paste-square-huge"]["fixed"]["width"],
            by_key["paste-square-huge"]["fixed"]["height"]) == (200, 200)
    assert (by_key["small-no-upscale"]["fixed"]["width"],
            by_key["small-no-upscale"]["fixed"]["height"],
            by_key["small-no-upscale"]["fixed"]["constrainedBy"]) == (120, 90, "none")
    assert by_key["tiny"]["fixed"]["constrainedBy"] == "none"
    assert r["summary"]["legacyOversizedCount"] == 3
    assert r["summary"]["fixedOversizedCount"] == 0
    assert r["summary"]["allFixedFit"] is True


def test_bubble_png_source_and_upscale_probe():
    r = mod.stk_bubble_size(1)
    assert r["pngSourceProbe"]["parsed"]["width"] == 400
    assert r["pngSourceProbe"]["constrained"] == {
        "width": 240, "height": 180, "constrainedBy": "width", "scale": 0.6,
    }
    up = r["allowUpscaleProbe"]["size50Into240x200"]
    assert (up["width"], up["height"], up["constrainedBy"]) == (200, 200, "height")
    assert r["cssGuard"]["maxWidth100"] is True
    assert r["cssGuard"]["objectFitContain"] is True


def test_constrain_size_engine_direct():
    c = mod.constrain_size(3000, 2000)
    assert (c["width"], c["height"], c["constrainedBy"]) == (240, 160, "width")
    assert mod.constrain_size(120, 90)["constrainedBy"] == "none"
    bad = mod.constrain_size(0, 0)
    assert bad["dimensionUnknown"] is True and (bad["width"], bad["height"]) == (120, 120)


# ---------------------------------------------------------------------------
# 6. 删除按二次确认
# ---------------------------------------------------------------------------

def test_delete_cancel_keeps_item():
    r = mod.stk_delete_confirm(1)
    assert r["fix_verified"] is True
    chain = r["cancelChain"]
    assert chain["target"] == "galaxy-11"
    assert chain["longpressOpenedDialog"] is True
    assert chain["cancelResult"]["acted"] is True
    assert chain["itemKeptAfterCancel"] is True
    assert chain["storeRemoved"] == []


def test_delete_confirm_removes_only_after_confirmation():
    r = mod.stk_delete_confirm(1)
    chain = r["confirmChain"]
    assert chain["target"] == "galaxy-07"
    assert chain["longpressOpenedDialog"] is True
    assert chain["presentBeforeConfirm"] is True
    assert chain["presentAfterConfirm"] is False
    assert chain["removedIds"] == ["galaxy-07"]
    assert chain["packRemainingCount"] == 23
    assert chain["transitionEvents"] == ["request-confirm", "confirm-delete"]
    assert chain["persistence"]["writes"] == 1
    assert r["legacy"]["confirmationSteps"] == 0
    assert r["legacy"]["dialogShown"] is False
    assert r["legacy"]["removedOnLongpress"] == ["galaxy-07"]


def test_delete_edge_probes_and_dialog_markup():
    r = mod.stk_delete_confirm(1)
    edge = r["edgeProbes"]
    assert edge["confirmWithoutRequest"]["acted"] is False
    assert edge["cancelWithoutRequest"]["acted"] is False
    assert edge["unknownIdRequest"]["ok"] is False
    assert edge["garbageRequestsAllSafe"] is True
    assert edge["doubleConfirm"]["firstActed"] is True
    assert edge["doubleConfirm"]["secondActed"] is False
    assert edge["doubleConfirm"]["removedIds"] == ["galaxy-03"]
    assert r["htmlEvidence"]["roleAlertdialog"] is True
    assert r["htmlEvidence"]["ariaModal"] is True
    assert r["htmlEvidence"]["confirmAction"] is True
    assert r["htmlEvidence"]["cancelAction"] is True
    assert r["dialogCopy"]["confirmText"] == "删除"
    assert r["dialogCopy"]["cancelText"] == "取消"


# ---------------------------------------------------------------------------
# 生命周期流水线
# ---------------------------------------------------------------------------

def test_load_bundle(reports):
    ld = reports["load_sticker"]
    assert ld["loaded"] is True
    assert len(ld["files"]) == 6
    assert all(ld["config"][k] for k in mod.PIPELINE_CONFIG)
    assert ld["stickerCount"] == 38
    assert ld["favoriteFeedTotal"] == 31
    assert ld["recentIds"][0] == "stk-wave-03"


def test_build_view(reports):
    b = reports["build_sticker"]
    assert b["built"] is True
    assert b["cellCount"] == 17  # 最近 5 + 星河首页 6 + 精选首页 6
    galaxy = b["favoriteSections"][0]
    assert galaxy["packId"] == "pack-galaxy" and galaxy["total"] == 24
    assert galaxy["pagination"]["hasMore"] is True
    assert galaxy["pagination"]["nextPage"] == 2
    assert b["gestureConfig"]["independent"] is True


def test_render_html_contains_all_fix_evidence(reports):
    r = reports["render_sticker"]
    assert r["rendered"] is True and r["htmlChars"] > 10000
    assert all(r["evidence"].values())
    html = r["html"]
    for token in (
        'data-stk-cell', 'data-stk-longpress="500"', 'data-move-tolerance="10"',
        "LONG_PRESS_MS = 500", "stopPropagation", "stk:longpress",
        'data-stk-load-more', 'data-action="confirm-delete"',
        'data-action="cancel-delete"', 'role="alertdialog"',
        "background: transparent", "max-width: 100%", "max-height: 200px",
        "object-fit: contain", "#1c1c1e",
    ):
        assert token in html, token


def test_validate_canonical_and_bad_probes(reports):
    v = reports["validate_sticker"]
    assert v["valid"] is True and v["status"] == "pass"
    assert v["badProbeCount"] == 6
    assert v["badDocumentsRejected"] == 6
    assert v["allBadProbesRejected"] is True


def test_metrics_stable_counters(reports):
    c = reports["metrics_sticker"]["counters"]
    assert c["recent_events_total"] == 5
    assert c["recent_unique"] == 5
    assert c["recent_top_id"] == "stk-wave-03"
    assert c["favorite_pack_total"] == 24
    assert c["favorite_pages"] == 4
    assert c["favorite_legacy_unreachable"] == 18
    assert c["panel_close_count_main_run"] == 0
    assert c["alpha_gray_ring_pixels_fixed"] == 0
    assert c["alpha_gray_ring_pixels_legacy"] == 1331
    assert c["bubble_wide_fixed"] == [240, 160]
    assert c["bubble_tall_fixed"] == [60, 200]
    assert c["delete_confirmed_removed"] == 1
    assert c["replay_events"] == 19


def test_audit_nine_stages(reports):
    a = reports["audit_sticker"]
    assert a["passed"] is True
    assert a["stageCount"] == 9
    assert [e["stage"] for e in a["events"]] == [
        "load", "build", "recent-order", "favorite-page", "longpress-gesture",
        "alpha-edge", "bubble-size", "delete-confirm", "canonical-replay",
    ]
    assert all(e["ok"] for e in a["events"])
    assert len(a["fingerprint"]) == 64


def test_fallback_junk_battery_and_retry(reports):
    fb = reports["fallback_sticker"]
    assert fb["probesTotal"] == 18
    assert fb["probesOk"] == 18 and fb["allSafe"] is True
    assert fb["fallbackState"]["userCanRetry"] is True
    assert fb["fallbackState"]["retryButton"] == "重试"
    err = mod.fallback_sticker({"error": "网络断了"})
    assert err["fallbackState"]["error"] == "网络断了"
    assert err["fallbackState"]["userCanRetry"] is True


def test_determinism_cross_call(reports):
    d1 = reports["determinism_sticker"]
    d2 = mod.determinism_sticker(1)
    assert d1["deterministic"] is True
    assert len(d1["hash"]) == 64
    assert d1["hashes"][0] == d1["hashes"][1]
    assert d1["hash"] == d2["hash"]


def test_replay_canonical_script(reports):
    rp = reports["replay_sticker"]
    assert rp["events"] == 19 and rp["transitions"] == 19
    assert all(t["ok"] for t in rp["transitionRecords"])
    assert rp["allRequirementsMet"] is True
    assert all(rp["requirements"].values())
    final = rp["final"]
    assert final["recentEventOrderIds"] == ["stk-wave-03", "stk-heart-02", "stk-fire-01"]
    assert final["recentIdsAfterDelete"] == ["stk-wave-03", "stk-heart-02"]
    assert final["removedIds"] == ["stk-fire-01"]
    assert final["favoritePagesLoaded"] == {"pack-galaxy": 4}
    assert final["favoriteLoadedUnique"] == 24
    assert final["deleteChain"] == {"requests": 2, "cancels": 1, "confirms": 1}
    assert final["pasteResults"][0]["fixed"] == [240, 160]
    assert all(final["renderEvidence"].values())


def test_replay_custom_and_junk_scripts():
    custom = mod.replay_sticker([{"op": "init"}, {"op": "type", "text": "hello"}])
    assert custom["events"] == 2 and custom["transitions"] == 2
    assert custom["final"]["composerText"] == "hello"
    assert all(t["ok"] for t in custom["transitionRecords"])

    junk = mod.replay_sticker([{"type": "weird"}, "junk", None, 123])
    assert junk["events"] == 4 and junk["transitions"] == 4
    assert all(not t["ok"] for t in junk["transitionRecords"])
