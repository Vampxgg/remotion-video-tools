"""Rendered fixture only. Playwright is an optional test dependency, never used by the worker."""

import io
from pathlib import Path

import pytest
from PIL import Image

from services.boss_ocr.client import Budget
from services.boss_ocr.mapping import query
from services.boss_ocr.recognize import evidence, merge_segments
from services.boss_ocr.schema import Halt
from services.boss_ocr.session import Session, check_page_result

ROOT = Path(__file__).resolve().parents[1] / "services/boss_ocr"
HTML = """<base href="https://www.zhipin.com/">
<style>body{font:24px Microsoft YaHei;margin:35px} .job-sec-text{width:500px;line-height:2}
.job-name,.salary,.company-name{display:inline-block} .job-detail-box{margin-top:32px}</style>
<div class="user-nav"><div class="user-name">测试</div></div>
<div>深圳</div><input value="工业机器人编程">
<li class="job-card-wrapper"><a href="/job_detail/alpha.html?from=x" class="job-name">机器人调试工程师</a>
<span class="company-name">示例电商</span><div class="job-info"><span class="job-area">深圳·南山区</span>
<ul class="tag-list"><li>本科</li><li>1-3年</li></ul></div><span class="salary">15-25K·13薪</span></li>
<div class="job-detail-box"><a href="/job_detail/alpha.html" class="job-name">机器人调试工程师</a>
<div class="company-name">示例电商</div><div class="salary">15-25K·13薪</div>
<div class="job-sec-text">岗位职责<br>负责工业机器人调试与维护。<br>任职要求<br>熟悉自动化设备与现场调试。</div></div>
<div class="options-pages"><a class="next disabled">下一页</a></div>"""


def test_segment_integrity_and_id(tmp_path):
    image = Image.effect_noise((100, 300), 48).convert("RGB")
    base = tmp_path / "sample"
    parts = []
    for i, (start, end) in enumerate(((0, 190), (126, 300))):
        image.crop((0, start, 100, end)).save(f"{base}-{i}.png")
        parts.append(
            {"width": 100, "height": end - start, "offset": start, "total": 300}
        )
    png = merge_segments(base, parts)
    assert Image.open(io.BytesIO(png)).tobytes() == image.tobytes()
    with pytest.raises(Halt, match="不完整"):
        merge_segments(base, parts[:1])
    image.crop((0, 100, 100, 274)).save(f"{base}-1.png")
    with pytest.raises(Halt, match="重叠"):
        merge_segments(base, parts)
    Image.new("RGB", (100, 190), "white").save(f"{base}-0.png")
    with pytest.raises(Halt, match="像素异常.*0.00"):
        merge_segments(base, parts)
    Image.new("RGB", (101, 190), "white").save(f"{base}-0.png")
    with pytest.raises(Halt, match="尺寸异常.*101"):
        merge_segments(base, parts)
    card = {"url": "https://www.zhipin.com/job_detail/a.html"}
    with pytest.raises(Halt, match="ID"):
        evidence(
            card,
            {"card": card, "row": {"url": card["url"].replace("a.html", "A.html")}},
            base,
        )


def test_rendered_preview_and_real_ocr(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    script = (
        """async ({op,args})=>{
        const shots=[];
        const page={url:()=>args.url,evaluate:(f,d)=>f(d),screenshot:async cfg=>shots.push(cfg)};
        const extract="""
        + (ROOT / "page.js").read_text("utf8")
        + ";\n"
        + (ROOT / "ego_capture.js").read_text("utf8")
        + """
        return [await sampleJob({},page,op,args,extract),shots];
    }"""
    )
    with pw.sync_playwright() as runtime:
        browser = runtime.chromium.launch(headless=True, channel="chrome")
        page = browser.new_page()
        page.route("**/*", lambda route: route.abort())
        page.set_content(HTML)
        args = query("工业机器人编程", 101280600, {})
        files = []

        def call(op, params, budget):
            result, shots = page.evaluate(script, {"op": op, "args": params})
            for shot in shots:
                files.append(Path(shot["path"]))
                page.screenshot(**shot)
            return result

        session = Session(tmp_path)
        session.call = call
        try:
            budget = Budget(60)
            listing = session.search(args, budget)
            assert listing["more"] is False
            card = listing["cards"][0]
            assert card["url"] == "https://www.zhipin.com/job_detail/alpha.html"
            row, issues = session.detail(args, card, budget)
            assert files and all(not path.exists() for path in files)
            assert not issues and row["salary"] == "15-25K·13薪"
            assert row["jd"].endswith("现场调试。")
            assert call("search", {**args, "city": "广州"}, budget)["status"] == "scope"
            page.evaluate("""() => document.body.insertAdjacentHTML('afterbegin',
                '<div class="filter-condition"><span class="cur-city-label">深圳</span> 公司行业(3)' +
                '<div class="select-list" hidden><a class="active" ka="sel-industry-24">餐饮</a>' +
                '<a class="active" ka="sel-industry-25">食品/饮料/烟酒</a>' +
                '<a class="active" ka="sel-industry-88">检测/认证/知识产权</a></div></div>')""")
            for requested in ("100609,101001,101101,101303", "100609,101001,101303"):
                scoped = query("工业机器人编程", 101280600, {"industry": requested})
                observed = call("search", scoped, budget)
                with pytest.raises(Halt, match="农/林/牧/渔") as err:
                    check_page_result("search", scoped, observed, budget)
                assert err.value.code == "invalid_industry_filter"
                assert budget.diagnostic["actual_filters"] == {"公司行业": 3}
            match = query(
                "工业机器人编程", 101280600, {"industry": "100609,101001,101101"}
            )
            check_page_result("search", match, call("search", match, budget), budget)
            page.evaluate("document.body.prepend('安全验证')")
            assert call("search", args, budget)["status"] == "blocked"
        finally:
            browser.close()
            session.close()
