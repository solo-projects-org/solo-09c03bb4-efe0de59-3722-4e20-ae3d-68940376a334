"""Flask 页面与 API 端到端流程测试（临时 SQLite）。"""

import io
import json
import re

import pytest

from app import create_app


@pytest.fixture()
def app(tmp_path):
    db_path = tmp_path / "test_audit.db"
    app = create_app(str(db_path))
    app.config.update(TESTING=True)
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


def _create_demo(client, key="sample"):
    resp = client.post(f"/cases/demo/{key}", follow_redirects=False)
    assert resp.status_code == 302
    location = resp.headers["Location"]
    case_id = int(location.rstrip("/").split("/")[-1])
    return case_id, location


def test_health_and_index(client):
    assert client.get("/healthz").status_code == 200
    page = client.get("/")
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "最少换班" in body
    assert "sample_shifts.csv" in body or "一键载入" in body


def test_sample_download(client):
    resp = client.get("/samples/sample.csv")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    assert "现用加注量" in text
    assert len([ln for ln in text.splitlines() if ln.strip()]) == 6


def test_demo_detail_shows_excessive_baseline(client):
    case_id, location = _create_demo(client)
    page = client.get(location)
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert "现用账闭合" in body
    assert "耗油超额" in body
    assert "1,780" in body


def test_full_verification_invalidation_flow_html_and_api(client):
    case_id, location = _create_demo(client)

    # 初始搜索：最少 1 张，第 3 班
    resp = client.post(f"/api/cases/{case_id}/search")
    data = resp.get_json()
    assert data["ok"] is True
    assert data["result"]["plan"]["swap_shift_nos"] == [3]
    assert data["result"]["min_swap_count"] == 1

    page = client.post(f"/cases/{case_id}/search", follow_redirects=True)
    body = page.get_data(as_text=True)
    assert "至少换" in body
    assert "第 3 班" in body

    # 核实第 3 班（网页表单，pos 为 0-based）
    resp = client.post(
        f"/cases/{case_id}/verify",
        data={"pos": "2", "action": "verify"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "已核实" in body
    # 旧方案使用第 3 班备选 -> 页面必须显示已不可用
    assert "已不可用" in body
    assert "失效原因" in body

    # API 中旧方案 usability 也必须为不可用
    detail = client.get(f"/api/cases/{case_id}").get_json()
    old_plan = detail["plans"][-1] if detail["plans"][0]["id"] < detail["plans"][-1]["id"] else detail["plans"][0]
    plan3 = next(p for p in detail["plans"] if p["swapped_shift_nos"] == [3])
    assert plan3["usability"]["usable"] is False
    assert plan3["usability"]["conflict_shift_nos"] == [3]

    # 重新搜索 -> 第 1、4 班，2 张
    search = client.post(f"/api/cases/{case_id}/search").get_json()
    assert search["result"]["found"] is True
    assert search["result"]["min_swap_count"] == 2
    assert search["result"]["plan"]["swap_shift_nos"] == [1, 4]

    detail = client.get(f"/api/cases/{case_id}").get_json()
    pair_plan = next(p for p in detail["plans"] if p["swapped_shift_nos"] == [1, 4])
    assert pair_plan["usability"]["usable"] is True
    assert pair_plan["is_current_optimal"] is True
    plan3 = next(p for p in detail["plans"] if p["swapped_shift_nos"] == [3])
    assert plan3["usability"]["usable"] is False

    # 再核实第 1 班 -> 没有方案
    client.post(f"/api/cases/{case_id}/verify", json={"shift_no": 1, "verified": True})
    search = client.post(f"/api/cases/{case_id}/search").get_json()
    assert search["result"]["found"] is False
    assert search["result"]["reason_code"] == "no_opposite_plan"

    page = client.get(f"/cases/{case_id}").get_data(as_text=True)
    assert "找不到结论相反的闭合账" in page


def test_unclosed_demo_blocks_search(client):
    case_id, _ = _create_demo(client, "unclosed")
    body = client.get(f"/cases/{case_id}").get_data(as_text=True)
    assert "现用账不闭合" in body
    assert "不作比较" in body

    data = client.post(f"/api/cases/{case_id}/search").get_json()
    assert data["result"]["comparable"] is False
    assert data["result"]["found"] is False


def test_upload_csv_via_multipart_and_analyze_api(client):
    csv_bytes = (
        "班次,时间,现用加注量,现用耗油量,备选加注量,备选耗油量\n"
        "1,08:00,400,300,250,250\n"
        "2,12:00,200,400,200,420\n"
        "3,16:00,500,250,350,100\n"
        "4,20:00,100,450,100,350\n"
        "5,24:00,300,380,450,380\n"
    ).encode()

    resp = client.post(
        "/api/cases",
        data={
            "name": "上传测试",
            "initial_stock": "1000",
            "final_stock": "720",
            "capacity": "2000",
            "fuel_limit": "1650",
            "csv_file": (io.BytesIO(csv_bytes), "report.csv"),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_analyze_api(client):
    payload = {
        "initial_stock": 1000,
        "final_stock": 720,
        "capacity": 2000,
        "fuel_limit": 1650,
        "verified": [3],
        "csv_text": (
            "班次,现用加注量,现用耗油量,备选加注量,备选耗油量\n"
            "1,400,300,250,250\n2,200,400,200,420\n3,500,250,350,100\n"
            "4,100,450,100,350\n5,300,380,450,380\n"
        ),
    }
    resp = client.post("/api/analyze", json=payload)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["ok"] is True
    assert data["plan"]["swap_shift_nos"] == [1, 4]

    # shifts 结构化输入
    payload2 = {
        "initial_stock": 0, "final_stock": 0, "capacity": 1000, "fuel_limit": 300,
        "shifts": [
            {"cur_refuel": 100, "cur_consume": 100, "alt_refuel": 250, "alt_consume": 250},
            {"cur_refuel": 100, "cur_consume": 100, "alt_refuel": 100, "alt_consume": 100},
        ],
    }
    data2 = client.post("/api/analyze", json=payload2).get_json()
    assert data2["plan"]["total_consume"] == 350
    assert data2["plan"]["conclusion"] == "exceeds"


def test_reject_more_than_14_shifts_api(client):
    rows = ["班次,现用加注量,现用耗油量,备选加注量,备选耗油量"]
    for i in range(15):
        rows.append(f"{i+1},0,10,0,10")
    resp = client.post(
        "/api/analyze",
        json={
            "initial_stock": 0, "final_stock": 0, "capacity": 1000, "fuel_limit": 100,
            "csv_text": "\n".join(rows),
        },
    )
    assert resp.status_code == 400
    assert "14" in resp.get_json()["error"]


def test_form_upload_page_error_flash(client):
    resp = client.post(
        "/cases",
        data={
            "name": "坏文件",
            "initial_stock": "10", "final_stock": "10", "capacity": "100", "fuel_limit": "50",
            "csv_text": "foo,bar\n1,2\n",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "无法识别 CSV 表头" in resp.get_data(as_text=True)
