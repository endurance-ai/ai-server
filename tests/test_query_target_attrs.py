"""쿼리 텍스트 → target 속성 추출 (search_service._query_target_attrs).

에이전트가 fit/fabric 을 구조화 인자로 안 넘기고 free-text 쿼리에만 담는
실측 패턴을 보완해, 잠들어 있던 속성정렬 rerank(attr_fit/attr_material)가
켜지도록 하는 배선의 회귀 테스트.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.search_service import (
    _extract_fit_from_text,
    _extract_material_from_text,
    _extract_mood_from_text,
    _extract_pattern_from_text,
    _extract_season_from_text,
    _extract_sleeve_from_text,
    _extract_texture_from_text,
    _query_target_attrs,
    _season_labels,
)


def _item(
    search_query: str = "",
    *,
    fit=None,
    fabric=None,
    pattern=None,
    neckline=None,
    length=None,
    sleeve_length=None,
    leg_shape=None,
    search_query_ko=None,
) -> SimpleNamespace:
    return SimpleNamespace(
        search_query=search_query,
        search_query_ko=search_query_ko,
        fit=fit,
        fabric=fabric,
        pattern=pattern,
        neckline=neckline,
        length=length,
        sleeve_length=sleeve_length,
        leg_shape=leg_shape,
    )


# ── fit 추출 ────────────────────────────────────────────────────────────────


def test_extract_fit_english_word_boundary():
    assert _extract_fit_from_text("oversized hoodie sweatpants women") == {"oversized"}
    assert _extract_fit_from_text("slim fit jeans") == {"slim", "skinny"}


def test_extract_fit_multiword_hyphen_variants():
    # "wide-leg" / "wide leg" / "wideleg" 모두 relaxed 로.
    assert _extract_fit_from_text("wide leg trousers") == {"relaxed"}
    assert _extract_fit_from_text("wide-leg trousers") == {"relaxed"}


def test_extract_fit_boxy_maps_to_boxy_value():
    # feature_metadata.fit 에 'boxy' 값이 존재 → 쿼리 boxy 가 boxy 후보와 매칭돼야.
    assert "boxy" in _extract_fit_from_text("boxy tee")


def test_extract_fit_korean():
    assert _extract_fit_from_text("오버핏 후드") == {"oversized"}
    assert _extract_fit_from_text("슬림한 청바지") == {"slim", "skinny"}


def test_extract_fit_none_when_absent():
    assert _extract_fit_from_text("elegant midi dress") == set()
    assert _extract_fit_from_text("") == set()


# ── 무드 추출 (A: 무드 rerank 발화 경로 — 에이전트가 mood arg 를 거의 안 채움) ──


def test_extract_mood_korean_and_english():
    assert _extract_mood_from_text("그런지 크롭 티셔츠") == {"그런지"}
    assert _extract_mood_from_text("minimal street outfit") == {"미니멀룩", "스트릿"}
    assert _extract_mood_from_text("y2k 미니스커트") == {"y2k"}


def test_extract_mood_none_when_absent():
    # 무드어 없는 순수 속성 쿼리엔 오탐 없음.
    assert _extract_mood_from_text("블랙 카고 팬츠") == set()
    assert _extract_mood_from_text("") == set()


def test_query_target_attrs_mood_from_text():
    # mood arg 없이 텍스트만으로도 target_attrs["mood"] 발화(부스트 트리거).
    out = _query_target_attrs(_item("고프코어 바람막이"))
    assert out.get("mood") == {"고프코어"}


def test_mood_arg_out_of_vocab_is_mapped_or_dropped():
    # 운영 실측(9/1~10/3 무드 인자 43회 중 24회 사전 밖): 근접 표기는 태그로 매핑, 나머지는 버림.
    def q(mood, text=""):
        return _query_target_attrs(SimpleNamespace(search_query=text, mood=mood)).get("mood", set())

    assert q("미니멀") == {"미니멀룩"}
    assert q("minimalist") == {"미니멀룩"}
    assert q("streetwear") == {"스트릿"}
    assert q("Workwear Casual") == {"워크웨어"}
    assert q("아슬레저") == {"애슬레저/요가"}
    assert q("Y2K") == {"y2k"}
    assert q("dating") == set()  # 상황이지 무드가 아님(사람 검토)
    assert q("비즈니스 캐주얼") == set()
    assert q("키치") == set()
    # 2026-10-03 사람 검토로 추가한 매핑
    assert q("sensual feminine") == {"핫걸", "란제리코어", "코케트"}
    assert q("romantic") == {"코케트", "발레코어"}
    assert q("dark avant-garde") == {"다크웨어", "해체주의"}


def test_dark_alone_is_not_darkwear():
    # 'dark' 단독은 색 표현이라 다크웨어로 잡지 않는다.
    assert _extract_mood_from_text("dark green coat") == set()


def test_mood_arg_out_of_vocab_does_not_block_text_mood():
    # 예전엔 인자가 있으면 텍스트 추출을 건너뛰어, "dating" 이 텍스트의 미니멀룩까지 막았다.
    out = _query_target_attrs(SimpleNamespace(search_query="minimal blouse women", mood="dating"))
    assert out.get("mood") == {"미니멀룩"}


def test_extract_mood_lovely_multi_tag():
    # 러블리/걸리시 → 코케트 + 발레코어(데이터 근거 멀티태그). 모리걸 제외.
    assert _extract_mood_from_text("러블리한 원피스") == {"코케트", "발레코어"}
    assert _extract_mood_from_text("걸리시 룩") == {"코케트", "발레코어"}
    assert "모리걸" not in _extract_mood_from_text("러블리한 스타일")


def test_extract_mood_sexy_multi_tag():
    # 섹시/관능 → 핫걸 + 란제리코어 + 나이트클러빙(엄브렐라). 리조트/Y2K는 제외.
    assert _extract_mood_from_text("섹시한 원피스") == {"핫걸", "란제리코어", "나이트클러빙"}
    assert _extract_mood_from_text("관능적인 룩") == {"핫걸", "란제리코어"}
    assert "리조트" not in _extract_mood_from_text("섹시한 룩")


def test_military_is_camo_pattern_not_mood():
    # 밀리터리는 무드가 아니라 pattern(camo) 지배 (윤영: 워크웨어 단독 아님, 카모가 대표).
    assert "워크웨어" not in _extract_mood_from_text("밀리터리 재킷")
    out = _query_target_attrs(_item("밀리터리 카고 팬츠"))
    assert out.get("pattern") == {"camo"}
    assert "mood" not in out


def test_extract_sleeve_length():
    # 소매 어휘 → sleeve_length vocab (에이전트가 arg 안 넣고 text 에 묻는 것 보완).
    assert _extract_sleeve_from_text("long sleeve sweater") == {"long"}
    assert _extract_sleeve_from_text("롱슬리브 니트") == {"long"}
    assert _extract_sleeve_from_text("반팔 티셔츠") == {"short"}
    assert _extract_sleeve_from_text("민소매 원피스") == {"sleeveless"}
    assert _extract_sleeve_from_text("나시") == {"sleeveless"}


def test_sleeve_7bu_pants_no_false_positive():
    # '7부 팬츠'는 기장(다리)이지 소매가 아님 → sleeve 미발화(bare 7부 제외).
    assert _extract_sleeve_from_text("7부 팬츠") == set()
    assert _extract_sleeve_from_text("7부소매 니트") == {"three_quarter"}


def test_query_target_attrs_sleeve_from_text():
    out = _query_target_attrs(_item("롱슬리브 니트"))
    assert out.get("sleeve_length") == {"long"}


def test_vintage_is_texture_not_mood():
    # "빈티지"는 무드 코어가 아님(직교 성질) → mood 미발화, texture 축으로.
    assert _extract_mood_from_text("빈티지 카고팬츠") == set()
    assert _extract_texture_from_text("빈티지 카고팬츠") == {"washed", "distressed"}
    out = _query_target_attrs(_item("빈티지 데님 자켓"))
    assert "mood" not in out
    assert out.get("texture") == {"washed", "distressed"}


# ── material 추출 ───────────────────────────────────────────────────────────


def test_extract_material_english():
    assert _extract_material_from_text("black leather jacket") == {"leather"}
    assert _extract_material_from_text("raw denim") == {"denim"}


def test_extract_material_canonicalizes_variants():
    assert _extract_material_from_text("knitted sweater") == {"knit"}
    assert _extract_material_from_text("gore-tex shell") == {"gore-tex"}


def test_extract_material_korean_multichar_only():
    assert _extract_material_from_text("가죽 자켓") == {"leather"}
    assert _extract_material_from_text("데님 셔츠") == {"denim"}


def test_extract_material_none_when_absent():
    assert _extract_material_from_text("elegant midi dress") == set()


def test_target_attrs_nylon_and_polyester_count_as_same_material():
    # 사진으로 구분이 안 돼 VLM 이 나일론 바람막이를 polyester 로도 태깅한다(2026-10-02 실측).
    assert _query_target_attrs(_item("nylon windbreaker"))["material"] == {"nylon", "polyester"}
    assert _query_target_attrs(_item("폴리에스터 바람막이"))["material"] == {"polyester", "nylon"}
    assert _query_target_attrs(_item("", fabric="nylon"))["material"] == {"nylon", "polyester"}


def test_target_attrs_other_materials_not_expanded():
    assert _query_target_attrs(_item("linen shirt"))["material"] == {"linen"}


# ── pattern 추출 ────────────────────────────────────────────────────────────


def test_extract_pattern_english():
    assert _extract_pattern_from_text("striped shirt") == {"striped"}
    assert _extract_pattern_from_text("plaid flannel") == {"checked"}
    assert _extract_pattern_from_text("leopard print coat") == {"animal"}


def test_extract_pattern_korean():
    assert _extract_pattern_from_text("체크 셔츠") == {"checked"}
    assert _extract_pattern_from_text("꽃무늬 원피스") == {"floral"}


def test_extract_pattern_excludes_solid():
    # solid 는 카탈로그 기본값이라 매핑에서 제외 → 추출 안 됨.
    assert _extract_pattern_from_text("solid black tee") == set()


def test_extract_pattern_none_when_absent():
    assert _extract_pattern_from_text("elegant midi dress") == set()


# ── _query_target_attrs 통합 ─────────────────────────────────────────────────


def test_target_attrs_from_free_text_fires_both_axes():
    out = _query_target_attrs(_item("oversized leather jacket"))
    assert out["fit"] == {"oversized"}
    assert out["material"] == {"leather"}


def test_target_attrs_fires_pattern_axis():
    out = _query_target_attrs(_item("striped cotton shirt"))
    assert out["pattern"] == {"striped"}
    assert out["material"] == {"cotton"}


def test_target_attrs_structured_fit_takes_precedence():
    # 구조화 fit 이 있으면 텍스트 추출을 덮어쓴다(우선).
    out = _query_target_attrs(_item("slim jeans", fit="oversized"))
    assert out["fit"] == {"oversized"}


def test_target_attrs_material_unions_structured_and_text():
    out = _query_target_attrs(_item("wool coat", fabric="cashmere"))
    assert out["material"] == {"cashmere", "wool"}


def test_target_attrs_empty_for_attributeless_query():
    assert _query_target_attrs(_item("midi dress")) == {}


def test_target_attrs_reads_korean_query_field():
    out = _query_target_attrs(_item("", search_query_ko="오버핏 니트"))
    assert out["fit"] == {"oversized"}
    assert out["material"] == {"knit"}


# ── 명시 속성 arg (2026-08-31: material→fabric / pattern / neckline) ──────────


def test_target_attrs_structured_pattern_unions_with_text():
    # 명시 pattern arg 가 텍스트 추출과 합집합. (텍스트 없이 arg 만으로도 발동.)
    out = _query_target_attrs(_item("cotton shirt", pattern="striped"))
    assert out["pattern"] == {"striped"}
    assert out["material"] == {"cotton"}


def test_target_attrs_structured_neckline_arg_only():
    # neckline 은 텍스트 추출기가 없어 명시 arg 로만 target 세팅된다.
    out = _query_target_attrs(_item("knit sweater", neckline="v-neck"))
    assert out["neckline"] == {"v-neck"}
    assert out["material"] == {"knit"}
    # arg 없으면 텍스트에 넥라인 단어가 있어도 안 잡힘(추출기 부재).
    assert "neckline" not in _query_target_attrs(_item("v-neck knit sweater"))


def test_target_attrs_v26_axes_length_sleeve_leg():
    # v2.6 축(product_features_v26) — 명시 arg 로만 target 세팅.
    out = _query_target_attrs(_item("wide jeans", length="full", sleeve_length="long", leg_shape="wide"))
    assert out["length"] == {"full"}
    assert out["sleeve_length"] == {"long"}
    assert out["leg_shape"] == {"wide"}


def test_target_attrs_length_cropped_normalizes_to_crop():
    # length vocab 중복(crop/cropped) → 'cropped' 를 'crop' 으로 정규화.
    assert _query_target_attrs(_item("cropped pants", length="cropped"))["length"] == {"crop"}


# ── season (2026-09-28) ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "season"),
    [
        ("여름 원피스", "summer"),
        ("summer linen dress", "summer"),
        ("한겨울 패딩", "winter"),
        ("winter coat", "winter"),
        ("가을 니트", "transitional"),
        ("봄 자켓", "transitional"),
        ("간절기 아우터", "transitional"),
        ("fall jacket", "transitional"),
    ],
)
def test_season_extracted(text, season):
    assert _extract_season_from_text(text) == {season}


@pytest.mark.parametrize("text", ["봄버 자켓", "bomber jacket", "waterfall cardigan", "검정 코트", ""])
def test_season_not_extracted_without_season_word(text):
    assert _extract_season_from_text(text) == set()


def test_target_attrs_season_from_query_text():
    assert _query_target_attrs(_item("summer dress"))["season"] == {"summer"}
    assert "season" not in _query_target_attrs(_item("black coat"))


def test_season_bonus_only_for_matching_label():
    from app.scoring.personalize_rerank import RerankWeights, _attr_align_bonus

    w = RerankWeights(attr_season=0.10)
    target = {"season": {"summer"}}
    summer = {"feature_metadata": {"season": "summer"}}
    allseason = {"feature_metadata": {"season": "all_season"}}
    winter = {"feature_metadata": {"season": "winter"}}
    assert _attr_align_bonus(summer, w, target) == pytest.approx(0.10)
    assert _attr_align_bonus(allseason, w, target) == 0.0
    assert _attr_align_bonus(winter, w, target) == 0.0


def test_knit_transitional_counts_as_winter():
    """니트는 간절기 라벨이어도 겨울에 입는다 — winter 요청에도 가산."""
    from app.scoring.personalize_rerank import RerankWeights, _attr_align_bonus

    assert _season_labels("transitional", "knitwear") == ["transitional", "winter"]
    assert _season_labels("summer", "knitwear") == ["summer"]
    assert _season_labels("transitional", "outerwear") == ["transitional"]
    assert _season_labels(None, "knitwear") is None

    w = RerankWeights(attr_season=0.10)
    knit = {"feature_metadata": {"season": _season_labels("transitional", "knitwear")}}
    coat = {"feature_metadata": {"season": _season_labels("transitional", "outerwear")}}
    assert _attr_align_bonus(knit, w, {"season": {"winter"}}) == pytest.approx(0.10)
    assert _attr_align_bonus(knit, w, {"season": {"transitional"}}) == pytest.approx(0.10)
    assert _attr_align_bonus(knit, w, {"season": {"summer"}}) == 0.0
    assert _attr_align_bonus(coat, w, {"season": {"winter"}}) == 0.0


def test_target_attrs_season_from_item_hint():
    """영어 쿼리에 계절어가 없어도 dispatch 가 실은 item.season(유저 원문)으로 target."""
    for hint in ("winter", "summer", "transitional"):
        item = _item("jacket")
        item.season = hint
        assert _query_target_attrs(item)["season"] == {hint}
    item = _item("jacket")
    item.season = "bogus"
    assert "season" not in _query_target_attrs(item)


# ── fit 인자가 카탈로그 어휘 밖일 때 (2026-10-03) ─────────────────────────────
# dev DB 9/1~10/2 search_products fit 인자 36건 중 2건이 "straight"(카탈로그 fit
# 어휘에 없음, leg_shape 어휘). 예전엔 인자가 있으면 텍스트 추출을 건너뛰어,
# 아무 상품과도 일치하지 않는 "straight" 하나만 target 으로 남았다.


def test_fit_arg_out_of_vocab_falls_back_to_text():
    # 9/3 운영 호출 재현: fit="straight", 문장에 cropped 가 있음
    out = _query_target_attrs(
        _item("high-rise cropped straight-leg flat-front olive cotton trousers women", fit="straight")
    )
    assert out.get("fit") == {"cropped"}


def test_fit_arg_out_of_vocab_without_text_fit_is_dropped():
    # 9/8 운영 호출 재현: 문장에도 fit 단어가 없으면 fit 축 target 없음
    out = _query_target_attrs(_item("black high-rise straight wool trousers women", fit="straight"))
    assert "fit" not in out


@pytest.mark.parametrize(
    ("arg", "expected"),
    [("fitted", {"slim", "skinny"}), ("boxy", {"oversized", "relaxed", "boxy"}), ("longline", {"longline"})],
)
def test_fit_arg_in_vocab_still_wins_over_text(arg, expected):
    out = _query_target_attrs(_item("oversized coat", fit=arg))
    assert out["fit"] == expected


# ── 축별 인자 표기 정규화 (2026-10-03 사람 검토) ──────────────────────────────
# dev DB 9/1~10/2 search_products 인자에서 카탈로그 값과 표기만 달라 가산이 0이던 값들.


def _item_v26(search_query: str = "", **kw) -> SimpleNamespace:
    base = _item(search_query)
    for k in ("surface", "texture", "design_details", "season", "wash", "graphics", "mood"):
        setattr(base, k, None)
    for k, v in kw.items():
        setattr(base, k, v)
    return base


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("crew-neck", "crew"), ("scoop-neck", "scoop"), ("notch-collar", "collared"), ("high-neck", "mock")],
)
def test_neckline_arg_spelling_maps_to_catalog(raw, expected):
    assert _query_target_attrs(_item_v26("top", neckline=raw))["neckline"] == {expected}


def test_sleeve_three_quarter_hyphen_maps_to_underscore():
    assert _query_target_attrs(_item_v26("blouse", sleeve_length="three-quarter"))["sleeve_length"] == {"three_quarter"}


def test_leg_bootcut_maps_to_flare():
    assert _query_target_attrs(_item_v26("jeans", leg_shape="bootcut"))["leg_shape"] == {"flare"}


@pytest.mark.parametrize(("raw", "expected"), [("button-front", "buttoned"), ("shirring", "ruched")])
def test_design_details_spelling_maps_to_catalog(raw, expected):
    assert _query_target_attrs(_item_v26("dress", design_details=raw))["design_details"] == {expected}


@pytest.mark.parametrize("raw", ["raglan", "zip", "celestial", "drape"])
def test_design_details_out_of_vocab_is_dropped(raw):
    assert "design_details" not in _query_target_attrs(_item_v26("top", design_details=raw))


def test_material_lace_moves_to_texture():
    out = _query_target_attrs(_item_v26("black blouse", fabric="lace"))
    assert "lace" in out["texture"]
    assert "lace" not in out.get("material", set())


def test_fit_straight_moves_to_leg_shape():
    # 9/8 운영 호출 재현
    out = _query_target_attrs(_item_v26("black high-rise straight wool trousers women", fit="straight"))
    assert out["leg_shape"] == {"straight"}
    assert "fit" not in out


def test_design_distressed_moves_to_texture():
    out = _query_target_attrs(_item_v26("jeans", design_details="distressed"))
    assert "distressed" in out["texture"]
    assert "design_details" not in out
