"""双窗口自测脚本：模拟两个浏览器窗口对同一张档案图并发圈注。

用法: python3 tests/selftest.py [base_url]   默认 http://127.0.0.1:8000
覆盖：
  1. 上传校验（非 PNG / 超 4096 拒绝）
  2. 两窗口各自加框、互相可见
  3. 撤掉一框后，仍被其他框盖住的像素继续遮黑，独占区域恢复原图
  4. 预览后另一窗口保存改动 -> 下载被拒 409
  5. 重新核对后下载成功，黑块已按圈注写进原尺寸 PNG
  6. 下载受理后生成期间，另一窗口照常保存，且出图仍是核对时的圈注
"""

import io
import random
import sys
import threading
import time

import requests
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def check(name, cond, extra=""):
    print(("PASS  " if cond else "FAIL  ") + name + (f"  [{extra}]" if extra else ""))
    if not cond:
        FAILURES.append(name)


def make_image(w, h, seed=0):
    """生成内容可复现的测试图（随机色块 + 渐变），便于逐像素比对。"""
    rnd = random.Random(seed)
    small = Image.new("RGB", (64, 48))
    px = small.load()
    for y in range(48):
        for x in range(64):
            px[x, y] = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
    return small.resize((w, h), Image.NEAREST)


def png_bytes(img):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def upload(session, name, img, expect_ok=True):
    r = session.post(f"{BASE}/upload",
                     files={"file": (name, png_bytes(img), "image/png")},
                     allow_redirects=False)
    if expect_ok:
        assert r.status_code == 302, f"upload failed: {r.status_code} {r.text[:200]}"
        return r.headers["Location"].rstrip("/").split("/")[-1]
    return r


def get_state(session, doc):
    r = session.get(f"{BASE}/api/doc/{doc}/boxes")
    assert r.status_code == 200, r.text[:200]
    return r.json()


def add_box(session, doc, box):
    r = session.post(f"{BASE}/api/doc/{doc}/boxes", json=box)
    assert r.status_code == 200, r.text[:200]
    return r.json()


def del_box(session, doc, box_id):
    r = session.delete(f"{BASE}/api/doc/{doc}/boxes/{box_id}")
    assert r.status_code == 200, r.text[:200]
    return r.json()


def preview(session, doc):
    r = session.get(f"{BASE}/api/doc/{doc}/preview?t={time.time()}")
    assert r.status_code == 200, r.text[:200]
    ver = int(r.headers["X-Annotations-Version"])
    return ver, Image.open(io.BytesIO(r.content)).convert("RGB")


def download(session, doc, version):
    return session.post(f"{BASE}/api/doc/{doc}/download", json={"version": version})


def expected_redaction(orig, boxes):
    img = orig.copy().convert("RGB")
    from PIL import ImageDraw
    d = ImageDraw.Draw(img)
    for b in boxes:
        d.rectangle([b["x"], b["y"], b["x"] + b["w"] - 1, b["y"] + b["h"] - 1],
                    fill=(0, 0, 0))
    return img


def images_equal(a, b):
    if a.size != b.size:
        return False
    from PIL import ImageChops
    return ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox() is None


def main():
    win_a = requests.Session()  # 窗口 A
    win_b = requests.Session()  # 窗口 B

    r = win_a.get(f"{BASE}/")
    check("首页可访问", r.status_code == 200)

    # ---------- 上传校验 ----------
    r = win_a.post(f"{BASE}/upload",
                   files={"file": ("a.txt", b"not a png", "text/plain")},
                   allow_redirects=False)
    check("拒绝非 PNG 上传", r.status_code == 400)

    too_big = make_image(4097, 10, seed=99)
    r = win_a.post(f"{BASE}/upload",
                   files={"file": ("big.png", png_bytes(too_big), "image/png")},
                   allow_redirects=False)
    check("拒绝最长边 > 4096 的 PNG", r.status_code == 400)

    # ---------- 功能主流程 ----------
    orig = make_image(1800, 1200, seed=1)
    doc = upload(win_a, "scan1.png", orig)
    r = win_a.get(f"{BASE}/doc/{doc}")
    check("圈注页可访问", r.status_code == 200)

    st = get_state(win_a, doc)
    check("新文档版本为 0 且无框", st["version"] == 0 and st["boxes"] == [])

    # 窗口 A 加框 1，窗口 B 加框 2（与框 1 重叠）、框 3
    st = add_box(win_a, doc, {"x": 100, "y": 100, "w": 200, "h": 150})
    check("A 加框后版本为 1", st["version"] == 1)
    st = add_box(win_b, doc, {"x": 250, "y": 200, "w": 200, "h": 150})
    st = add_box(win_b, doc, {"x": 900, "y": 600, "w": 300, "h": 200})
    check("B 加两框后版本为 3", st["version"] == 3)

    st_b = get_state(win_b, doc)
    st_a = get_state(win_a, doc)
    check("两窗口互相看到对方的 3 个框",
          len(st_a["boxes"]) == 3 and len(st_b["boxes"]) == 3)

    # 越界框被夹取到图内
    st = add_box(win_a, doc, {"x": 1750, "y": 1150, "w": 500, "h": 500})
    clamped = st["boxes"][-1]
    check("越界框被夹取到图内",
          (clamped["x"], clamped["y"], clamped["w"], clamped["h"]) == (1750, 1150, 50, 50))
    del_box(win_a, doc, clamped["id"])

    # 窗口 A 撤掉框 1：独占区恢复、与框 2 的重叠区仍遮黑
    st = get_state(win_a, doc)
    box1 = st["boxes"][0]
    st = del_box(win_a, doc, box1["id"])
    check("撤框后剩 2 个框", len(st["boxes"]) == 2)

    ver, prev_img = preview(win_a, doc)
    check("预览头携带圈注版本", ver == st["version"])
    o = orig.convert("RGB")
    check("撤框后独占区恢复原图", prev_img.getpixel((150, 150)) == o.getpixel((150, 150)))
    check("撤框后重叠区仍遮黑", prev_img.getpixel((275, 225)) == (0, 0, 0))
    check("框2独占区遮黑", prev_img.getpixel((400, 300)) == (0, 0, 0))
    check("框3区域遮黑", prev_img.getpixel((1000, 700)) == (0, 0, 0))
    check("未圈注区域不受影响", prev_img.getpixel((10, 10)) == o.getpixel((10, 10)))

    # ---------- 版本冲突：预览后另一窗口保存 -> 拒绝下载 ----------
    preview_ver, _ = preview(win_a, doc)          # A 核对预览
    add_box(win_b, doc, {"x": 1200, "y": 800, "w": 200, "h": 100})  # B 随后保存
    r = download(win_a, doc, preview_ver)
    check("预览后他窗保存 -> 下载被拒 409", r.status_code == 409)
    if r.status_code == 409:
        body = r.json()
        check("409 响应提示刷新", body.get("error") == "stale_version"
              and "current_version" in body)

    r = download(win_a, doc, 999999)
    check("错误版本号同样被拒", r.status_code == 409)
    r = win_a.post(f"{BASE}/api/doc/{doc}/download", json={})
    check("缺少版本号被拒 400", r.status_code == 400)

    # ---------- 重新核对后下载成功，逐像素校验 ----------
    cur = get_state(win_a, doc)
    ver2, _ = preview(win_a, doc)
    check("重新预览拿到最新版本", ver2 == cur["version"])
    r = download(win_a, doc, ver2)
    check("核对后下载成功", r.status_code == 200)
    check("下载为 PNG 附件",
          r.headers.get("Content-Type") == "image/png"
          and "attachment" in r.headers.get("Content-Disposition", ""))
    got = Image.open(io.BytesIO(r.content)).convert("RGB")
    check("下载图为原尺寸", got.size == (1800, 1200))
    expect = expected_redaction(orig, cur["boxes"])
    check("下载图黑块与圈注逐像素一致", images_equal(got, expect))

    # ---------- 下载受理后生成期间，另一窗口照常保存 ----------
    big = make_image(4096, 3000, seed=7)   # 大图拉长渲染时间
    doc2 = upload(win_a, "big.png", big)
    add_box(win_a, doc2, {"x": 100, "y": 100, "w": 500, "h": 400})
    add_box(win_b, doc2, {"x": 2000, "y": 1500, "w": 800, "h": 600})
    st2 = get_state(win_a, doc2)
    boxes_at_check = st2["boxes"]
    ver_big, _ = preview(win_a, doc2)

    result = {}

    def do_download():
        result["resp"] = download(win_a, doc2, ver_big)

    t = threading.Thread(target=do_download)
    t0 = time.time()
    t.start()
    time.sleep(0.3)  # 让下载请求先被受理（版本校验+快照已完成），渲染进行中
    st_save = add_box(win_b, doc2, {"x": 3500, "y": 2500, "w": 300, "h": 200})
    save_ok = len(st_save["boxes"]) == 3
    t.join()
    resp = result["resp"]
    check("下载生成期间另一窗口照常保存", save_ok and resp.status_code == 200,
          f"渲染+下载耗时 {time.time()-t0:.1f}s")
    got2 = Image.open(io.BytesIO(resp.content)).convert("RGB")
    check("受理后出图仍按核对时的圈注（不含后加的框）",
          images_equal(got2, expected_redaction(big, boxes_at_check)))
    check("后加的框已持久化", len(get_state(win_a, doc2)["boxes"]) == 3)

    # ---------- 删除不存在的框 ----------
    r = win_a.delete(f"{BASE}/api/doc/{doc}/boxes/424242")
    check("删除不存在的框返回 404", r.status_code == 404)

    print()
    if FAILURES:
        print(f"共 {len(FAILURES)} 项失败: {FAILURES}")
        sys.exit(1)
    print("全部自测通过。")


if __name__ == "__main__":
    main()
