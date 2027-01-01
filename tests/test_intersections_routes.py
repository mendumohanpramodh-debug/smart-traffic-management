"""Standalone tests for dashboard/intersections_routes.py."""

from __future__ import annotations

from flask import Flask
import pytest

from dashboard.intersections_routes import (
    intersections_bp,
    register_intersections_routes,
)

API_KEY = "test-intersections-api-key"
AUTH_HEADERS = {"X-API-Key": API_KEY}

SAMPLE_RECORDS = [
    {
        "intersection_id": "int-alpha",
        "name": "Alpha & 1st",
        "region": "north",
        "total_vehicles": 120,
        "violations": 4,
        "avg_wait_s": 18.5,
        "health_score": 92.0,
        "status": "online",
        "lanes": {"north": {"count": 30}, "south": {"count": 90}},
    },
    {
        "intersection_id": "int-beta",
        "name": "Beta & Main",
        "region": "north",
        "total_vehicles": 240,
        "violations": 10,
        "avg_wait_s": 34.0,
        "health_score": 71.5,
        "status": "degraded",
        "lanes": {"east": {"count": 110}, "west": {"count": 130}},
    },
    {
        "intersection_id": "int-gamma",
        "name": "Gamma Plaza",
        "region": "south",
        "total_vehicles": 90,
        "violations": 1,
        "avg_wait_s": 12.0,
        "health_score": 88.5,
        "status": "online",
        "lanes": {"north": {"count": 45}, "south": {"count": 45}},
    },
]


def _make_app(provider=None) -> Flask:
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret"
    app.config["API_KEY"] = API_KEY
    register_intersections_routes(app, provider=provider)
    return app


@pytest.fixture
def client():
    app = _make_app(provider=lambda: SAMPLE_RECORDS)
    return app.test_client()


def test_blueprint_metadata():
    assert intersections_bp.name == "intersections"
    assert intersections_bp.url_prefix == "/api/v1/intersections"


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/intersections",
        "/api/v1/intersections/int-alpha",
        "/api/v1/intersections/compare?ids=int-alpha,int-beta",
    ],
)
def test_unauthenticated_returns_401_with_no_store(client, path):
    resp = client.get(path)
    assert resp.status_code == 401
    assert resp.get_json() == {"error": "authentication required"}
    assert resp.headers.get("Cache-Control") == "no-store"


def test_invalid_api_key_returns_401(client):
    resp = client.get("/api/v1/intersections", headers={"X-API-Key": "wrong-key"})
    assert resp.status_code == 401
    assert resp.headers.get("Cache-Control") == "no-store"


def test_list_intersections_and_fleet_totals(client):
    resp = client.get("/api/v1/intersections", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"

    data = resp.get_json()
    assert data["count"] == 3
    assert data["filters"] == {"region": None, "status": None}
    assert [row["intersection_id"] for row in data["intersections"]] == [
        "int-alpha",
        "int-beta",
        "int-gamma",
    ]
    assert data["fleet_totals"] == {
        "intersection_count": 3,
        "total_vehicles": 450,
        "total_violations": 15,
        "avg_wait_s": 21.5,
        "avg_health_score": 84.0,
        "status_counts": {"degraded": 1, "online": 2},
    }


def test_list_intersections_filters_by_region_and_status(client):
    resp_region = client.get("/api/v1/intersections?region=NORTH", headers=AUTH_HEADERS)
    assert resp_region.status_code == 200
    data_region = resp_region.get_json()
    assert data_region["count"] == 2
    assert [r["intersection_id"] for r in data_region["intersections"]] == [
        "int-alpha",
        "int-beta",
    ]
    assert data_region["fleet_totals"]["total_vehicles"] == 360
    assert data_region["fleet_totals"]["total_violations"] == 14

    resp_status = client.get("/api/v1/intersections?status=online", headers=AUTH_HEADERS)
    assert resp_status.status_code == 200
    data_status = resp_status.get_json()
    assert data_status["count"] == 2
    assert [r["intersection_id"] for r in data_status["intersections"]] == [
        "int-alpha",
        "int-gamma",
    ]

    resp_both = client.get(
        "/api/v1/intersections?region=north&status=degraded", headers=AUTH_HEADERS
    )
    assert resp_both.status_code == 200
    data_both = resp_both.get_json()
    assert data_both["count"] == 1
    assert data_both["intersections"][0]["intersection_id"] == "int-beta"

    resp_empty = client.get("/api/v1/intersections?region=west", headers=AUTH_HEADERS)
    assert resp_empty.status_code == 200
    data_empty = resp_empty.get_json()
    assert data_empty["count"] == 0
    assert data_empty["intersections"] == []
    assert data_empty["fleet_totals"] == {
        "intersection_count": 0,
        "total_vehicles": 0,
        "total_violations": 0,
        "avg_wait_s": 0.0,
        "avg_health_score": 0.0,
        "status_counts": {},
    }


def test_mapping_provider_fills_missing_id_and_supports_none_provider():
    mapping_provider = {
        "int-east": {
            "name": "East Gate",
            "region": "east",
            "total_vehicles": 50,
            "violations": 0,
            "avg_wait_s": 10.0,
            "health_score": 99.0,
            "status": "online",
            "lanes": {"north": {"count": 50}},
        }
    }
    app = _make_app(provider=mapping_provider)
    c = app.test_client()
    resp = c.get("/api/v1/intersections/int-east", headers=AUTH_HEADERS)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["intersection_id"] == "int-east"
    assert body["name"] == "East Gate"

    empty_app = _make_app(provider=None)
    empty_resp = empty_app.test_client().get("/api/v1/intersections", headers=AUTH_HEADERS)
    assert empty_resp.status_code == 200
    assert empty_resp.get_json()["count"] == 0


def test_get_intersection_detail_200_and_404(client):
    resp_ok = client.get("/api/v1/intersections/int-beta", headers=AUTH_HEADERS)
    assert resp_ok.status_code == 200
    assert resp_ok.headers.get("Cache-Control") == "no-store"
    body = resp_ok.get_json()
    assert body["intersection_id"] == "int-beta"
    assert body["name"] == "Beta & Main"
    assert body["region"] == "north"
    assert body["total_vehicles"] == 240
    assert body["violations"] == 10
    assert body["avg_wait_s"] == 34.0
    assert body["health_score"] == 71.5
    assert body["status"] == "degraded"
    assert body["lanes"] == {"east": {"count": 110}, "west": {"count": 130}}

    resp_missing = client.get("/api/v1/intersections/does-not-exist", headers=AUTH_HEADERS)
    assert resp_missing.status_code == 404
    assert resp_missing.headers.get("Cache-Control") == "no-store"
    assert resp_missing.get_json() == {
        "error": "intersection not found",
        "intersection_id": "does-not-exist",
    }


def test_compare_ranking_averages_and_deltas_default_health_score(client):
    resp = client.get(
        "/api/v1/intersections/compare?ids=int-beta,int-alpha,int-gamma&sort_by=health_score",
        headers=AUTH_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.headers.get("Cache-Control") == "no-store"

    data = resp.get_json()
    assert data["count"] == 3
    assert data["requested_ids"] == ["int-beta", "int-alpha", "int-gamma"]
    assert data["sort_by"] == "health_score"
    assert data["order"] == "desc"

    # Fleet averages: vehicles=450/3=150, violations=15/3=5, wait=64.5/3=21.5, health=252/3=84.0
    assert data["fleet_averages"] == {
        "total_vehicles": 150.0,
        "violations": 5.0,
        "avg_wait_s": 21.5,
        "health_score": 84.0,
    }
    assert data["best_performer"] == {
        "intersection_id": "int-alpha",
        "name": "Alpha & 1st",
        "metric": "health_score",
        "value": 92.0,
    }
    assert data["worst_performer"] == {
        "intersection_id": "int-beta",
        "name": "Beta & Main",
        "metric": "health_score",
        "value": 71.5,
    }

    rows = data["comparisons"]
    assert [r["intersection_id"] for r in rows] == ["int-alpha", "int-gamma", "int-beta"]
    assert [r["rank"] for r in rows] == [1, 2, 3]

    # Delta checks against fleet averages
    assert rows[0]["deltas_from_average"] == {
        "total_vehicles": -30.0,
        "violations": -1.0,
        "avg_wait_s": -3.0,
        "health_score": 8.0,
    }
    assert rows[1]["deltas_from_average"] == {
        "total_vehicles": -60.0,
        "violations": -4.0,
        "avg_wait_s": -9.5,
        "health_score": 4.5,
    }
    assert rows[2]["deltas_from_average"] == {
        "total_vehicles": 90.0,
        "violations": 5.0,
        "avg_wait_s": 12.5,
        "health_score": -12.5,
    }


def test_compare_lower_is_better_metrics_and_explicit_order(client):
    resp_wait = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-beta,int-gamma&sort_by=avg_wait_s",
        headers=AUTH_HEADERS,
    )
    assert resp_wait.status_code == 200
    data_wait = resp_wait.get_json()
    assert data_wait["order"] == "asc"
    assert [r["intersection_id"] for r in data_wait["comparisons"]] == [
        "int-gamma",
        "int-alpha",
        "int-beta",
    ]
    assert data_wait["best_performer"]["intersection_id"] == "int-gamma"
    assert data_wait["worst_performer"]["intersection_id"] == "int-beta"

    resp_desc = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-beta,int-gamma&sort_by=violations&order=desc",
        headers=AUTH_HEADERS,
    )
    assert resp_desc.status_code == 200
    data_desc = resp_desc.get_json()
    assert data_desc["order"] == "desc"
    assert [r["intersection_id"] for r in data_desc["comparisons"]] == [
        "int-beta",
        "int-alpha",
        "int-gamma",
    ]
    # Best/worst remain semantically defined (lowest violations is best)
    assert data_desc["best_performer"]["intersection_id"] == "int-gamma"
    assert data_desc["worst_performer"]["intersection_id"] == "int-beta"


def test_compare_validation_errors_400_and_unknown_404(client):
    # Missing ids
    resp_none = client.get("/api/v1/intersections/compare", headers=AUTH_HEADERS)
    assert resp_none.status_code == 400
    assert resp_none.headers.get("Cache-Control") == "no-store"

    # Fewer than 2 unique ids
    resp_one = client.get("/api/v1/intersections/compare?ids=int-alpha", headers=AUTH_HEADERS)
    assert resp_one.status_code == 400

    # Duplicate single id deduplicates to 1 -> 400
    resp_dup = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-alpha", headers=AUTH_HEADERS
    )
    assert resp_dup.status_code == 400

    # More than 20 unique ids -> 400
    too_many = ",".join(f"int-{i}" for i in range(21))
    resp_many = client.get(
        f"/api/v1/intersections/compare?ids={too_many}", headers=AUTH_HEADERS
    )
    assert resp_many.status_code == 400

    # Invalid sort_by -> 400
    resp_sort = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-beta&sort_by=invalid_metric",
        headers=AUTH_HEADERS,
    )
    assert resp_sort.status_code == 400
    assert "allowed" in resp_sort.get_json()

    # Invalid order -> 400
    resp_order = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-beta&order=sideways",
        headers=AUTH_HEADERS,
    )
    assert resp_order.status_code == 400

    # Unknown intersection ID -> 404
    resp_unknown = client.get(
        "/api/v1/intersections/compare?ids=int-alpha,int-missing", headers=AUTH_HEADERS
    )
    assert resp_unknown.status_code == 404
    assert resp_unknown.headers.get("Cache-Control") == "no-store"
    assert resp_unknown.get_json() == {
        "error": "unknown intersection ID(s)",
        "missing_ids": ["int-missing"],
    }
