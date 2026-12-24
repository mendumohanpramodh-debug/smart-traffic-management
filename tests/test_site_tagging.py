from __future__ import annotations

import pytest

from core.site_tagging import (
    TAG_MAX_LENGTH,
    SiteTagIndex,
    TaggedSite,
    TagRequirement,
    TagSelector,
    normalize_tags,
    parse_selector,
)


class TestNormalizeTags:
    def test_valid_normalization_and_sorting(self) -> None:
        raw = {
            "Tier": " Arterial ",
            "region": "Downtown",
            "corridor": "main-st_01.north",
        }
        result = normalize_tags(raw)
        assert result == {
            "corridor": "main-st_01.north",
            "region": "downtown",
            "tier": "arterial",
        }
        assert list(result.keys()) == ["corridor", "region", "tier"]

    def test_empty_mapping_returns_empty_dict(self) -> None:
        assert normalize_tags({}) == {}

    def test_max_length_boundary_allowed(self) -> None:
        key_63 = "k" * TAG_MAX_LENGTH
        val_63 = "v" * TAG_MAX_LENGTH
        assert normalize_tags({key_63: val_63}) == {key_63: val_63}

    def test_exceeding_max_length_rejected(self) -> None:
        with pytest.raises(ValueError, match="exceeds maximum 63"):
            normalize_tags({"k" * (TAG_MAX_LENGTH + 1): "ok"})
        with pytest.raises(ValueError, match="exceeds maximum 63"):
            normalize_tags({"ok": "v" * (TAG_MAX_LENGTH + 1)})

    @pytest.mark.parametrize(
        "bad_tags",
        [
            {"": "downtown"},
            {"   ": "downtown"},
            {"region": ""},
            {"region": "   "},
            {"bad key": "downtown"},
            {"region": "down town"},
            {"region/sub": "downtown"},
            {"region": "downtown!"},
            {"region@1": "downtown"},
            {"region": "a,b"},
        ],
    )
    def test_invalid_keys_and_values_rejected(self, bad_tags: dict[str, str]) -> None:
        with pytest.raises(ValueError):
            normalize_tags(bad_tags)

    def test_duplicate_key_after_normalization_rejected(self) -> None:
        with pytest.raises(ValueError, match="Duplicate tag key"):
            normalize_tags({"region": "downtown", "Region": "uptown"})

    def test_non_mapping_and_non_string_rejected(self) -> None:
        with pytest.raises(TypeError):
            normalize_tags([("region", "downtown")])  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            normalize_tags({123: "downtown"})  # type: ignore[dict-item]
        with pytest.raises(TypeError):
            normalize_tags({"region": 123})  # type: ignore[dict-item]


class TestTagSelector:
    def test_empty_selector_matches_everything(self) -> None:
        sel = parse_selector("")
        assert sel == TagSelector()
        assert sel.matches({})
        assert sel.matches({"region": "downtown"})
        assert parse_selector("   ").matches({"a": "b"})

    def test_equality_and_double_equals(self) -> None:
        sel = parse_selector("region=downtown")
        assert sel.matches({"region": "downtown"})
        assert not sel.matches({"region": "uptown"})
        assert not sel.matches({})

        sel_eq2 = parse_selector("region == downtown")
        assert sel_eq2 == sel
        assert str(sel_eq2) == "region=downtown"

    def test_inequality_matches_different_value_or_absent_key(self) -> None:
        sel = parse_selector("tier!=local")
        assert sel.matches({"tier": "arterial"})
        assert sel.matches({"region": "downtown"})  # key absent -> matches !=
        assert not sel.matches({"tier": "local"})

    def test_in_operator(self) -> None:
        sel = parse_selector("corridor in (main-st, oak-ave)")
        assert sel.matches({"corridor": "main-st"})
        assert sel.matches({"corridor": "oak-ave"})
        assert not sel.matches({"corridor": "pine-rd"})
        assert not sel.matches({})
        assert str(sel) == "corridor in (main-st,oak-ave)"

    def test_in_operator_deduplicates_values(self) -> None:
        sel = parse_selector("corridor in (main-st, main-st, oak-ave)")
        assert sel.requirements == (
            TagRequirement(key="corridor", operator="in", values=("main-st", "oak-ave")),
        )

    def test_notin_operator_matches_non_member_or_absent_key(self) -> None:
        sel = parse_selector("corridor notin (main-st,oak-ave)")
        assert sel.matches({"corridor": "pine-rd"})
        assert sel.matches({"region": "downtown"})  # key absent -> matches notin
        assert not sel.matches({"corridor": "main-st"})
        assert not sel.matches({"corridor": "oak-ave"})
        assert str(sel) == "corridor notin (main-st,oak-ave)"

    def test_existence_and_negation(self) -> None:
        exists_sel = parse_selector("priority")
        assert exists_sel.matches({"priority": "high"})
        assert not exists_sel.matches({"region": "downtown"})

        neg_sel = parse_selector("!maintenance")
        assert neg_sel.matches({"region": "downtown"})
        assert not neg_sel.matches({"maintenance": "true"})

        # Keys literally named like operators still parse as existence checks
        assert parse_selector("in").matches({"in": "yes"})
        assert parse_selector("notin").matches({"notin": "yes"})

    def test_combined_and_clauses(self) -> None:
        expr = "region=downtown,tier!=local,corridor in (main-st,oak-ave),!maintenance"
        sel = TagSelector.parse(expr)
        assert len(sel.requirements) == 4
        assert str(sel) == expr

        assert sel.matches(
            {
                "region": "downtown",
                "tier": "arterial",
                "corridor": "main-st",
            }
        )
        # tier absent still satisfies tier!=local
        assert sel.matches({"region": "downtown", "corridor": "oak-ave"})
        # maintenance present fails !maintenance
        assert not sel.matches(
            {
                "region": "downtown",
                "tier": "arterial",
                "corridor": "main-st",
                "maintenance": "scheduled",
            }
        )
        # wrong region fails
        assert not sel.matches(
            {
                "region": "midtown",
                "tier": "arterial",
                "corridor": "main-st",
            }
        )
        # wrong tier fails
        assert not sel.matches(
            {
                "region": "downtown",
                "tier": "local",
                "corridor": "main-st",
            }
        )
        # wrong corridor fails
        assert not sel.matches(
            {
                "region": "downtown",
                "tier": "arterial",
                "corridor": "elm-blvd",
            }
        )

    @pytest.mark.parametrize(
        "bad_expr",
        [
            ",region=downtown",
            "region=downtown,",
            "region=downtown,,tier=local",
            "region=",
            "=downtown",
            "tier!=",
            "!=local",
            "region===downtown",
            "region=!=downtown",
            "region=a=b",
            "!",
            "!region=downtown",
            "!corridor in (main-st)",
            "corridor in ()",
            "corridor in (   )",
            "corridor in (main-st,)",
            "corridor in (,main-st)",
            "corridor in (main-st,,oak-ave)",
            "corridor in (main-st",
            "corridor in main-st)",
            "corridor in (main-st))",
            "corridor in ((main-st))",
            "corridor in (main-st) extra",
            "corridor like (main-st)",
            "corridor > 5",
            "region downtown",
            "Region=downtown",
            "region=Downtown",
            "bad/key=val",
            "key=bad/val",
            f"{'k' * 64}=val",
            f"key={'v' * 64}",
        ],
    )
    def test_malformed_selectors_raise_value_error(self, bad_expr: str) -> None:
        with pytest.raises(ValueError):
            parse_selector(bad_expr)

    def test_non_string_selector_raises_type_error(self) -> None:
        with pytest.raises(TypeError):
            parse_selector(None)  # type: ignore[arg-type]


class TestSiteTagIndex:
    @pytest.fixture
    def index(self) -> SiteTagIndex:
        idx = SiteTagIndex()
        idx.upsert(
            "int-001",
            {
                "region": "downtown",
                "corridor": "main-st",
                "tier": "arterial",
                "camera_count": "4",
            },
        )
        idx.upsert(
            "int-002",
            {
                "region": "downtown",
                "corridor": "oak-ave",
                "tier": "collector",
                "maintenance": "active",
            },
        )
        idx.upsert(
            "int-003",
            {
                "region": "downtown",
                "corridor": "oak-ave",
                "tier": "local",
            },
        )
        idx.upsert(
            "int-004",
            {
                "region": "uptown",
                "corridor": "main-st",
                "tier": "arterial",
            },
        )
        idx.upsert(
            "int-005",
            {
                "region": "uptown",
                "tier": "arterial",
            },
        )
        return idx

    def test_upsert_get_remove_and_defensive_copies(self) -> None:
        idx = SiteTagIndex()
        raw = {"Region": "Downtown", "Tier": "Arterial"}
        created = idx.upsert("int-100", raw)
        assert isinstance(created, TaggedSite)
        assert created.site_id == "int-100"
        assert created.tags == {"region": "downtown", "tier": "arterial"}

        # Mutating caller dict or returned TaggedSite.tags does not affect index
        raw["region"] = "hacked"
        created.tags["region"] = "hacked"
        fetched = idx.get("int-100")
        assert fetched is not None
        assert fetched.tags == {"region": "downtown", "tier": "arterial"}
        assert "int-100" in idx
        assert len(idx) == 1

        # Upsert replaces previous tags cleanly
        idx.upsert("int-100", {"region": "midtown"})
        fetched2 = idx.get("int-100")
        assert fetched2 is not None
        assert fetched2.tags == {"region": "midtown"}
        assert idx.tag_summary() == {"region": {"midtown": 1}}

        # Remove existing and missing
        assert idx.remove("int-100") is True
        assert idx.remove("int-100") is False
        assert idx.get("int-100") is None
        assert len(idx) == 0

    def test_empty_site_id_rejected(self) -> None:
        idx = SiteTagIndex()
        with pytest.raises(ValueError, match="non-empty"):
            idx.upsert("   ", {"region": "downtown"})

    def test_query_with_various_selectors(self, index: SiteTagIndex) -> None:
        assert index.query() == ["int-001", "int-002", "int-003", "int-004", "int-005"]
        assert index.query("") == ["int-001", "int-002", "int-003", "int-004", "int-005"]
        assert index.query("region=downtown") == ["int-001", "int-002", "int-003"]
        assert index.query("region=downtown,tier!=local,corridor in (main-st,oak-ave),!maintenance") == [
            "int-001"
        ]
        assert index.query(parse_selector("tier=arterial,corridor notin (oak-ave)")) == [
            "int-001",
            "int-004",
            "int-005",
        ]
        assert index.query("corridor") == ["int-001", "int-002", "int-003", "int-004"]
        assert index.query("!corridor") == ["int-005"]
        assert index.query("region=nonexistent") == []

    def test_query_invalid_selector_type(self, index: SiteTagIndex) -> None:
        with pytest.raises(TypeError):
            index.query(123)  # type: ignore[arg-type]

    def test_group_by(self, index: SiteTagIndex) -> None:
        assert index.group_by("region") == {
            "downtown": ["int-001", "int-002", "int-003"],
            "uptown": ["int-004", "int-005"],
        }
        # int-005 lacks 'corridor', omitted by default
        assert index.group_by("corridor") == {
            "main-st": ["int-001", "int-004"],
            "oak-ave": ["int-002", "int-003"],
        }
        assert index.group_by("corridor", include_untagged=True) == {
            "_untagged": ["int-005"],
            "main-st": ["int-001", "int-004"],
            "oak-ave": ["int-002", "int-003"],
        }
        assert index.group_by("nonexistent") == {}
        with pytest.raises(ValueError):
            index.group_by("bad/key")

    def test_tag_summary(self, index: SiteTagIndex) -> None:
        assert index.tag_summary() == {
            "camera_count": {"4": 1},
            "corridor": {"main-st": 2, "oak-ave": 2},
            "maintenance": {"active": 1},
            "region": {"downtown": 3, "uptown": 2},
            "tier": {"arterial": 3, "collector": 1, "local": 1},
        }
        # Deterministic key ordering
        summary = index.tag_summary()
        assert list(summary.keys()) == [
            "camera_count",
            "corridor",
            "maintenance",
            "region",
            "tier",
        ]
        assert list(summary["tier"].keys()) == ["arterial", "collector", "local"]

        # Summary updates cleanly after removal
        index.remove("int-002")
        assert "maintenance" not in index.tag_summary()
        assert index.tag_summary()["region"] == {"downtown": 2, "uptown": 2}

    def test_tag_summary_empty_index(self) -> None:
        assert SiteTagIndex().tag_summary() == {}
