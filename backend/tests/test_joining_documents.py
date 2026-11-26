"""Employees: joining documents (HR only), based location, bench groups on the
list (26 Nov 2026).

Run:  cd backend && python -m pytest tests/test_joining_documents.py -q
"""
from __future__ import annotations

import io
import inspect

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from crm_deps import CurrentUser
from tests.test_bench_workspace import RMG, TODAY, _book
from tests.test_candidate_resumes import db  # noqa: F401
from models import Designation
from services import bench_desk as bd
from services import joining_documents as jd

HR = CurrentUser(id=7, username="hr", full_name="Hema HR", roles={"HR"})
ADMIN = CurrentUser(id=1, username="admin", full_name="Ada Admin", roles={"Admin"})
SALES = CurrentUser(id=9, username="sales", full_name="Sam Sales", roles={"Sales"})


def _upload(name="aadhaar.pdf", data=b"%PDF-1.4 test"):
    return UploadFile(filename=name, file=io.BytesIO(data))


def test_only_hr_and_admin_see_and_only_admin_keeps_the_list():
    assert jd.may_see(HR) and jd.may_see(ADMIN) and not jd.may_see(SALES) and not jd.may_see(RMG)
    assert jd.may_manage(ADMIN) and not jd.may_manage(HR)
    with pytest.raises(HTTPException) as e:
        jd.ensure_may_see(SALES)
    assert e.value.status_code == 403
    assert jd.state_of([], None) == "missing" and jd.state_of([{"name": "x"}], None) == "received"
    assert jd.state_of([], "not_applicable") == "not_applicable"


def test_checklist_upload_verify_and_the_admin_list(db, tmp_path, monkeypatch):
    monkeypatch.setattr(jd, "CRM_UPLOAD_DIR", tmp_path)
    asha, _bala, _chitra = _book(db)
    out = jd.checklist(db, asha)
    names = [i["name"] for g in out["groups"] for i in g["items"]]
    assert [g["name"] for g in out["groups"]] == ["Previous employment", "Education", "Identity Document Collection"]
    assert names[:2] == ["Last Company Appointment / Appraisal Letter", "Last Appraisal & Last 3 months' salary slips"]
    assert "Aadhaar Card" in names and "PAN Card" in names and "Photograph" in names
    assert out["summary"]["required"] == 9 and out["summary"]["required_done"] == 0 and out["summary"]["percent"] == 0

    aadhaar = next(i for g in out["groups"] for i in g["items"] if i["name"] == "Aadhaar Card")
    with pytest.raises(HTTPException):
        jd.set_mark(db, asha, aadhaar["type_id"], "verified", None, HR)      # nothing uploaded yet
    jd.add_files(db, asha, aadhaar["type_id"], [_upload(), _upload("back.jpg", b"\xff\xd8jpg")], HR)
    item = next(i for g in jd.checklist(db, asha)["groups"] for i in g["items"] if i["name"] == "Aadhaar Card")
    assert item["state"] == "received" and len(item["files"]) == 2
    assert item["files"][0]["original"] == "aadhaar.pdf" and item["files"][0]["uploaded_by_name"] == "Hema HR"
    assert item["files"][0]["url"].startswith(f"/api/joining-document-files/{asha.id}/")
    path, original = jd.file_path(db, asha.id, item["files"][0]["name"])
    assert path.read_bytes().startswith(b"%PDF") and original == "aadhaar.pdf"
    with pytest.raises(HTTPException):
        jd.file_path(db, asha.id + 1, item["files"][0]["name"])                # not this person's file
    with pytest.raises(HTTPException):
        jd.file_path(db, asha.id, "../../secret.pdf")

    jd.set_mark(db, asha, aadhaar["type_id"], "verified", "Original seen", HR)
    pg = next(i for g in jd.checklist(db, asha)["groups"] for i in g["items"] if i["name"].startswith("Post"))
    assert pg["required"] is False
    jd.set_mark(db, asha, pg["type_id"], "not_applicable", "No PG", HR)
    s = jd.checklist(db, asha)["summary"]
    assert s["required_done"] == 1 and s["verified"] == 1 and s["not_applicable"] == 1

    jd.remove_file(db, asha, aadhaar["type_id"], item["files"][1]["name"])
    jd.remove_file(db, asha, aadhaar["type_id"], item["files"][0]["name"])
    item = next(i for g in jd.checklist(db, asha)["groups"] for i in g["items"] if i["name"] == "Aadhaar Card")
    assert item["state"] == "missing" and item["files"] == []                 # verified needs a file

    # Admin adds a document → every employee sees it; one with files is hidden, not deleted
    t = jd.create_type(db, ADMIN, group="Identity Document Collection", name="Passport", required=False)
    assert any(i["name"] == "Passport" for g in jd.checklist(db, _bala)["groups"] for i in g["items"])
    with pytest.raises(HTTPException) as e:
        jd.create_type(db, ADMIN, group="identity document collection", name="passport")
    assert e.value.status_code == 409
    jd.add_files(db, asha, t.id, [_upload("pp.pdf")], HR)
    assert jd.delete_type(db, t.id) == "hidden"
    assert any(i["name"] == "Passport" for g in jd.checklist(db, asha)["groups"] for i in g["items"])
    assert not any(i["name"] == "Passport" for g in jd.checklist(db, _bala)["groups"] for i in g["items"])
    t2 = jd.create_type(db, ADMIN, group="Other", name="Bank details")
    assert jd.delete_type(db, t2.id) == "deleted"


def test_crm_files_never_serves_joining_documents():
    from routers.crm import files
    src = inspect.getsource(files.get_crm_file)
    assert "joining_documents" in src


def test_bench_suggestions_and_the_list_filter(db):
    asha, bala, chitra = _book(db)
    ceo = Designation(name="Director & CEO"); db.add(ceo); db.flush()
    chitra.designation_id = ceo.id
    db.flush()
    sug = bd.bench_suggestions(db, TODAY)
    assert [s["id"] for s in sug] == [chitra.id] and sug[0]["suggested_group"] == "management"
    mgmt = next(g for g in bd.groups_list(db) if g["key"] == "management")
    bd.move_people(db, [chitra.id], mgmt["id"], RMG)
    assert bd.bench_suggestions(db, TODAY) == []
    from routers.crm import employees
    src = inspect.getsource(employees.list_employees)
    assert "out_of_pool" in src and 'startswith("group:")' in src


def test_the_employees_list_keeps_management_off_the_bench(db):
    from crm_deps import PageParams
    from routers.crm.employees import list_employees
    asha, bala, chitra = _book(db)
    mgmt = next(g for g in bd.groups_list(db) if g["key"] == "management")
    pp = PageParams(page=1, limit=50, search=None, sort_by=None, sort_dir="desc")

    def ids(dep):
        out = list_employees(deployment=dep, pp=pp, db=db, user=HR)
        return {r["id"] for r in out["data"]}, out["meta"]

    bench_before, meta = ids("bench")
    assert chitra.id in bench_before and bala.id not in bench_before
    bd.move_people(db, [chitra.id], mgmt["id"], RMG)
    bench_after, meta = ids("bench")
    assert chitra.id not in bench_after and asha.id in bench_after
    assert ids(f"group:{mgmt['id']}")[0] == {chitra.id}
    assert ids("grouped")[0] == {chitra.id}
    assert any(g["key"] == "management" and g["members"] == 1 for g in meta["groups"])
    row = next(r for r in list_employees(pp=pp, db=db, user=HR)["data"] if r["id"] == chitra.id)
    assert row["group"]["name"] == "Management & leadership" and row["group"]["counts_as_bench"] is False
    with pytest.raises(HTTPException):
        list_employees(deployment="nonsense", pp=pp, db=db, user=HR)
