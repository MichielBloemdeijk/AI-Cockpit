"""Plan 21 stage 5: paging and ranges, seed steps, and trying a package for real before it is installed."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest

from app import app_platform
from app.app_platform import network
from app.app_platform.selection import select_records
from app.jarvis_tasks.task_mcp import _call
from app.main import app
from tests.test_app_builder import _app_tool, _build_workflow_enabled, _claimed_build, needs_browser

SCHEMA = {"type": "object", "properties": {"date": {"type": "string"}, "kcal": {"type": ["number", "null"]},
                                           "ok": {"type": "boolean"}}, "required": ["date"], "additionalProperties": False}
IMPORT = '''
def handle(input, cockpit):
    if input and input.get("fail"):
        raise ValueError("bad diary")
    lines = cockpit.files.read_text("seed/diary.csv").split()
    cockpit.data.put_many("entry", [{"key": f"e{n:05}", "value": {"date": line.split(",")[0], "kcal": int(line.split(",")[1])}}
                                    for n, line in enumerate(lines)])
    return {"imported": len(lines), "all": len(cockpit.data.all("entry"))}
'''
LOOKUP = '''
def handle(input, cockpit):
    response = cockpit.fetch("https://food.example.org/" + input["code"])
    if not response.ok:
        raise ValueError(f"lookup answered {response.status}")
    cockpit.data.put("entry", "looked-up", {"date": "2026-11-01", "kcal": response.json()["kcal"]})
    return response.json()
'''
UI = '''<!doctype html><html><body><p id="count"></p><button id="go">Look up</button><p id="found"></p>
<script src="/api/app-host/_sdk/cockpit-app.js"></script><script>
const show = async () => { document.querySelector("#count").textContent = (await cockpit.data.all("entry")).length + " entries"; };
cockpit.ready.then(show);
document.querySelector("#go").onclick = async () => {
  const found = await cockpit.functions.call("lookup", { code: "871" });
  document.querySelector("#found").textContent = found.kcal + " kcal";
  await show();
};
</script></body></html>'''


def diary(root: Path, *, version: int = 1, seed: bool = True, lines: int = 450, fail: bool = False) -> Path:
    for folder in ("ui", "schemas", "functions", "seed", "tests"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "ui" / "index.html").write_text(UI)
    (root / "schemas" / "entry.json").write_text(json.dumps(SCHEMA))
    (root / "functions" / "import_diary.py").write_text(IMPORT)
    (root / "functions" / "lookup.py").write_text(LOOKUP)
    (root / "seed" / "diary.csv").write_text("\n".join(f"2026-{1 + n % 12:02}-01,{n}" for n in range(lines)))
    (root / "cockpit-app.json").write_text(json.dumps({
        "schema": "cockpit-app.v1", "slug": "diary", "title": "Diary", "version": version,
        "ui": {"entry": "ui/index.html"}, "files": {"quota_mb": 10},
        "collections": {"entry": {"schema": "schemas/entry.json", "indexes": ["date"]}},
        "functions": {"import_diary": {"file": "functions/import_diary.py"},
                      "lookup": {"file": "functions/lookup.py", "trigger": {"http": "POST"}}},
        "grants": {"network": ["food.example.org"]},
        "seed": [{"name": "diary", "function": "import_diary", "input": {"fail": fail}, "collections": ["entry"],
                  "files": {"seed/diary.csv": "seed/diary.csv"}}] if seed else []}))
    return root


async def _pages(**query) -> list[dict]:
    found, cursor = [], None
    while True:
        page = await app_platform.query_page("diary", "entry", cursor=cursor, **query)
        found += page["records"]
        cursor = page["cursor"]
        if cursor is None:
            return found


@pytest.mark.asyncio
async def test_every_record_comes_back_once_in_order(tmp_path) -> None:
    await app_platform.install_package(diary(tmp_path / "app", seed=False))
    records = [{"key": f"e{n:05}", "value": {"date": f"2026-{1 + n % 12:02}-{1 + n % 28:02}", "kcal": None if n % 7 == 0 else n % 50}}
               for n in range(2_310)]
    for start in range(0, len(records), 500):
        await app_platform.put_records("diary", "entry", records[start:start + 500])
    assert len(await app_platform.query_records("diary", "entry", limit=5_000)) == 200
    stored = [{**record, "revision": 1, "updated_at": None} for record in records]
    for order in ("key", "-key", "date", "-date", "kcal", "-kcal"):
        found = [record["key"] for record in await _pages(order=order, limit=200)]
        assert len(found) == len(set(found)) == 2_310, order
        # The in-memory store of tests and tries orders and pages the same.
        memory, cursor = [], None
        while True:
            page = select_records(stored, order=order, limit=200, cursor=cursor)
            memory += [record["key"] for record in page["records"]]
            cursor = page["cursor"]
            if cursor is None:
                break
        assert memory == found, order
    assert len({record["key"] for record in await _pages(limit=200)}) == 2_310  # newest first, by time
    with pytest.raises(app_platform.RecordError, match="another order"):
        cursor = (await app_platform.query_page("diary", "entry", order="date", limit=5))["cursor"]
        await app_platform.query_page("diary", "entry", order="-date", limit=5, cursor=cursor)
    with pytest.raises(app_platform.RecordError, match="Unknown cursor"):
        await app_platform.query_page("diary", "entry", cursor="nonsense")


@pytest.mark.asyncio
async def test_ranges(tmp_path) -> None:
    await app_platform.install_package(diary(tmp_path / "app", seed=False))
    await app_platform.put_records("diary", "entry", [
        {"key": "a", "value": {"date": "2026-01-31", "kcal": 5, "ok": True}}, {"key": "b", "value": {"date": "2026-02-01", "kcal": 10.5}},
        {"key": "c", "value": {"date": "2026-03-01", "kcal": None}}, {"key": "d", "value": {"date": "2026-03-02"}}])
    stored = await app_platform.query_records("diary", "entry", order="key")
    for where, expected in (
            ({"date": {"gte": "2026-02-01", "lt": "2026-03-02"}}, ["b", "c"]), ({"kcal": {"gt": 5}}, ["b"]),
            ({"kcal": {"lte": 10.5}}, ["a", "b"]), ({"kcal": {"lt": "z"}}, []), ({"date": {"gt": 1}}, []),
            ({"kcal": None}, ["c", "d"]), ({"ok": True}, ["a"]), ({"kcal": 5}, ["a"]),
            ({"date": {"gte": "2026-01-01"}, "kcal": {"lt": 6}}, ["a"])):
        found = await app_platform.query_records("diary", "entry", where=where, order="key")
        assert [record["key"] for record in found] == expected, where
        memory = select_records(stored, where=where, order="key")["records"]
        assert [record["key"] for record in memory] == expected, where
    for where in ({"kcal": {}}, {"kcal": {"near": 1}}, {"kcal": {"gt": None}}, {"kcal": {"gt": True}}, {"kcal": [1]}, {"x.y": 1}):
        with pytest.raises(app_platform.RecordError):
            await app_platform.query_records("diary", "entry", where=where)
    answer = await _app_tool("query_app_data", {"app": "Diary", "where": {"kcal": {"gte": 0}}, "order": "kcal", "limit": 1})
    assert [record["key"] for record in answer["records"]] == ["a"]
    more = await _app_tool("query_app_data", {"app": "Diary", "where": {"kcal": {"gte": 0}}, "order": "kcal", "limit": 1,
                                              "cursor": answer["cursor"]})
    assert [record["key"] for record in more["records"]] == ["b"] and "cursor" not in more
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        token = (await client.post("/api/app-platform/apps/diary/session")).json()["token"]
        headers = {"Authorization": f"{app_platform.TOKEN_SCHEME} {token}"}
        first = (await client.get("/api/app-platform/data/diary/entry", params={"limit": 3, "order": "key"}, headers=headers)).json()
        rest = (await client.get("/api/app-platform/data/diary/entry", headers=headers,
                                 params={"limit": 3, "order": "key", "cursor": first["cursor"]})).json()
    assert [record["key"] for record in rest["records"]] == ["d"] and rest["cursor"] is None


@pytest.mark.asyncio
async def test_many_records_are_written_all_or_none(tmp_path) -> None:
    await app_platform.install_package(diary(tmp_path / "app", seed=False))
    await app_platform.put_record("diary", "entry", "a", {"date": "x"})
    assert await app_platform.put_records("diary", "entry", [{"key": "a", "value": {"date": "y"}},
                                                             {"key": "b", "value": {"date": "z"}}]) == 2
    assert (await app_platform.get_record("diary", "entry", "a"))["revision"] == 2
    for bad in ([{"key": "c", "value": {"date": "x"}}, {"key": "d", "value": {}}], [{"key": "c"}],
                [{"key": f"k{n}", "value": {"date": "x"}} for n in range(501)]):
        with pytest.raises(app_platform.RecordError):
            await app_platform.put_records("diary", "entry", bad)
    assert len(await app_platform.query_records("diary", "entry")) == 2


@pytest.mark.asyncio
async def test_seeds_run_once_and_only_into_empty_collections(tmp_path) -> None:
    first = await app_platform.install_package(diary(tmp_path / "v1"))
    [loaded] = await app_platform.run_seeds(first)
    assert loaded["status"] == "loaded" and loaded["records"] == {"entry": 450}
    assert loaded["output"] == {"imported": 450, "all": 450}
    assert app_platform.report_line(loaded) == "Loaded diary: 450 entry records."
    await app_platform.reset("diary")
    second = await app_platform.install_package(diary(tmp_path / "v2", version=2))
    assert await app_platform.run_seeds(second) == []  # not again, even when emptied
    assert await app_platform.query_records("diary", "entry") == []

    await app_platform.uninstall("diary")
    await app_platform.install_package(diary(tmp_path / "w1", seed=False))
    await app_platform.put_record("diary", "entry", "mine", {"date": "x"})
    later = await app_platform.install_package(diary(tmp_path / "w2", version=2))
    [skipped] = await app_platform.run_seeds(later)
    assert skipped["status"] == "skipped" and "1 entry" in skipped["why"]
    assert len(await app_platform.query_records("diary", "entry")) == 1

    await app_platform.uninstall("diary")
    broken = await app_platform.install_package(diary(tmp_path / "x1", fail=True))
    [failed] = await app_platform.run_seeds(broken)
    assert failed["status"] == "failed" and "bad diary" in failed["error"]
    assert await app_platform.recent_errors("diary") == []  # the builder sees it; no repair starts
    fixed = await app_platform.install_package(diary(tmp_path / "x2", version=2))
    assert (await app_platform.run_seeds(fixed))[0]["status"] == "loaded"


@pytest.mark.parametrize("change, message", [
    ({"function": "nope"}, "must be one of the app's functions"), ({"collections": ["other"]}, "no collection other"),
    ({"files": {"photos/a.csv": "seed/diary.csv"}}, "store files as seed/"),
    ({"files": {"seed/a.csv": "cockpit-app.json"}}, "inside seed/"), ({"files": {"seed/a.csv": "seed/../../x"}}, "escapes")])
def test_seed_steps_are_validated(tmp_path, change, message) -> None:
    from app.app_platform.manifest import load_package
    root = diary(tmp_path / "app")
    manifest = json.loads((root / "cockpit-app.json").read_text())
    manifest["seed"][0].update(change)
    (root / "cockpit-app.json").write_text(json.dumps(manifest))
    with pytest.raises(app_platform.ManifestError, match=message):
        load_package(root)


def _network(monkeypatch, status: int = 200) -> list[str]:
    asked = []

    async def fetch(grants, *, url, **_):
        network.check_url(url, grants)
        asked.append(url)
        return {"status": status, "url": url, "headers": {}, "body_base64": "eyJrY2FsIjogNDJ9"}  # {"kcal": 42}
    monkeypatch.setattr(network, "fetch", fetch)
    return asked


@needs_browser
@pytest.mark.asyncio
async def test_a_try_uses_the_real_network_on_a_copy_of_the_data(tmp_path, monkeypatch) -> None:
    asked = _network(monkeypatch)
    await app_platform.install_package(diary(tmp_path / "v1", seed=False))
    await app_platform.put_record("diary", "entry", "mine", {"date": "2026-10-01", "kcal": 1})
    await app_platform.put_file("diary", "seed/diary.csv", b"2026-01-01,1")
    report = await app_platform.try_package(
        diary(tmp_path / "v2", version=2), calls=[{"function": "lookup", "input": {"code": "999"}},
                                                  {"function": "import_diary", "input": {}}],
        steps=[{"expect_text": "3 entries"}, {"click": "#go"}, {"expect_text": "42 kcal", "selector": "#found"}],
        screenshots=tmp_path / "shots")
    assert report["ok"], report
    assert report["seed"][0]["status"] == "skipped"
    assert report["calls"][0]["output"] == {"kcal": 42} and report["calls"][0]["requests"] == {"food.example.org": 1}
    assert asked == ["https://food.example.org/999", "https://food.example.org/871"]
    assert report["records_before"] == {"entry": 1} and report["records_after"] == {"entry": 3}
    assert Path(report["ui"]["screenshot"]).is_file() and "42 kcal" in report["ui"]["text"]
    # Nothing real changed.
    assert [record["key"] for record in await app_platform.query_records("diary", "entry")] == ["mine"]
    assert (await app_platform.status("diary"))["recent_runs"] == []


@needs_browser
@pytest.mark.asyncio
async def test_a_new_app_seeds_and_fails_visibly_in_a_try(tmp_path, monkeypatch) -> None:
    _network(monkeypatch, status=503)
    report = await app_platform.try_package(diary(tmp_path / "v1"), calls=[], steps=[
        {"expect_text": "450 entries"}, {"click": "#go"}, {"expect_text": "kcal", "selector": "#found"}])
    assert report["seed"][0]["ok"] and report["seed"][0]["records"] == {"entry": 450}
    real = tmp_path / "export.csv"
    real.write_text("2026-01-01,1 2026-01-02,2")
    given = await app_platform.try_package(diary(tmp_path / "w1", seed=False), steps=[{"expect_text": "2 entries"}],
                                           calls=[{"function": "import_diary", "input": {}}], files={"seed/diary.csv": real})
    assert given["ok"] and given["calls"][0]["output"] == {"imported": 2, "all": 2}
    missing = await app_platform.try_package(tmp_path / "w1", calls=[], steps=[], files={"seed/diary.csv": tmp_path / "no"})
    assert missing["ok"] is False and "ui" not in missing
    assert report["ok"] is False and "lookup answered 503" in json.dumps(report["ui"])
    assert await app_platform.list_apps() == [] or "diary" not in [a.slug for a in await app_platform.list_apps()]


@pytest.mark.asyncio
async def test_a_build_is_installed_only_after_its_functions_ran_for_real(monkeypatch) -> None:
    _build_workflow_enabled(monkeypatch)
    asked = _network(monkeypatch, status=503)

    async def passes(root, *, screenshots=None):
        return {"ok": True, "problems": [], "tests": []}

    async def harness(job, **_):
        return {"tests": [{"ok": True, "error": None, "problems": [], "text": "", "screenshot": None}]}
    monkeypatch.setattr(app_platform, "check_package", passes)
    monkeypatch.setattr("app.app_platform.check.live._run_harness", harness)
    args = await _claimed_build("Build a new app: a diary")
    diary(args.workspace / "app")
    publication = {"title": "Built Diary", "body": "A diary.", "source_event_sequences": [], "operation_key": "publish"}

    refused = await _call("result_publish", publication, args)
    assert refused["status"] == "not_installed" and "app_try" in refused["problems"][0]
    await _call("app_try", {"calls": []}, args)  # runs the seed's function only
    refused = await _call("result_publish", publication, args)
    assert refused["problems"] == ["Run these functions on real input with app_try: lookup"]
    tried = await _call("app_try", {"calls": [{"function": "lookup", "input": {"code": "1"}}]}, args)
    assert tried["ok"] is False and len(asked) == 1
    # A change after the try has to be tried as well.
    page = args.workspace / "app" / "ui" / "index.html"
    page.write_text(page.read_text() + "<!-- later -->")
    assert "exact package" in (await _call("result_publish", publication, args))["problems"][0]
    await _call("app_try", {}, args)  # the functions didn't change, so they needn't run again

    published = await _call("result_publish", publication, args)
    assert published["status"] == "completed"
    from app.services.tasks.service import task_service
    body = (await task_service.get_task(args.task_id)).artifacts[0].content_json["content"]["body"]
    assert "Loaded diary: 450 entry records." in body and "Failed when tried for real: lookup" in body
    assert await _call("result_publish", publication, args) == published


def test_an_unchanged_package_needs_no_try(tmp_path) -> None:
    old, new = diary(tmp_path / "a"), diary(tmp_path / "b", version=2)
    assert app_platform.untried(new, None, old) == []
    (new / "ui" / "index.html").write_text(UI + " ")
    record = {"package": app_platform.tried_digests(new)["package"]}
    assert app_platform.untried(new, record, old) == []  # only the UI changed: its functions needn't run
    assert app_platform.untried(new, None, old)
