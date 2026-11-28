"""档案影印件遮盖工具。

档案员上传 PNG（最长边 <= 4096），多窗口在同一张图上拖框遮盖敏感内容，
圈注存入 SQLite。预览核对后可下载原尺寸、黑块已写入的 PNG。
下载按核对过的圈注版本出图；版本不一致则拒绝并提示刷新。
"""

import io
import os
import sqlite3
import uuid
from contextlib import closing

from flask import (Flask, abort, flash, g, jsonify, redirect,
                   render_template, request, send_file, url_for)
from PIL import Image, ImageDraw
from werkzeug.utils import secure_filename

MAX_SIDE = 4096
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "archive.db")

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "archive-redaction-dev-key")
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 上传上限 64MB
app.config["JSON_AS_ASCII"] = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id         TEXT PRIMARY KEY,
    filename   TEXT NOT NULL,
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    version    INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS boxes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id     TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    x          INTEGER NOT NULL,
    y          INTEGER NOT NULL,
    w          INTEGER NOT NULL,
    h          INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_boxes_doc ON boxes(doc_id);
"""


def connect(db_path):
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(DB_PATH)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    with closing(connect(DB_PATH)) as conn:
        conn.executescript(SCHEMA)


def fetch_state(conn, doc_id):
    """读取文档当前状态（版本号 + 全部圈注框）。须在事务内调用以保证一致。"""
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if doc is None:
        return None
    boxes = conn.execute(
        "SELECT id, x, y, w, h FROM boxes WHERE doc_id = ? ORDER BY id",
        (doc_id,),
    ).fetchall()
    return {
        "id": doc["id"],
        "filename": doc["filename"],
        "width": doc["width"],
        "height": doc["height"],
        "version": doc["version"],
        "boxes": [dict(b) for b in boxes],
    }


def render_redacted(doc_id, boxes):
    """把圈注框的并集涂黑，写进原尺寸 PNG，返回 PNG 字节。"""
    path = os.path.join(UPLOAD_DIR, doc_id + ".png")
    with Image.open(path) as im:
        im = im.convert("RGB")
        draw = ImageDraw.Draw(im)
        for b in boxes:
            # Pillow 的 rectangle 包含右下边界，故 -1
            draw.rectangle(
                [b["x"], b["y"], b["x"] + b["w"] - 1, b["y"] + b["h"] - 1],
                fill=(0, 0, 0),
            )
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()


# ---------------- 页面 ----------------

@app.get("/")
def index():
    db = get_db()
    docs = db.execute(
        "SELECT d.*, (SELECT COUNT(*) FROM boxes b WHERE b.doc_id = d.id) AS box_count "
        "FROM documents d ORDER BY d.created_at DESC, d.id"
    ).fetchall()
    return render_template("index.html", docs=docs, max_side=MAX_SIDE)


@app.post("/upload")
def upload():
    f = request.files.get("file")
    if f is None or f.filename == "":
        flash("请选择要上传的 PNG 文件")
        return redirect(url_for("index"))
    data = f.read()
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "仅支持 PNG 文件", 400
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            width, height = im.size
            fmt = im.format
    except Exception:
        return "文件损坏或不是有效的 PNG", 400
    if fmt != "PNG":
        return "仅支持 PNG 文件", 400
    if max(width, height) > MAX_SIDE:
        return f"图片最长边不得超过 {MAX_SIDE} 像素（当前 {max(width, height)}）", 400

    doc_id = uuid.uuid4().hex
    with open(os.path.join(UPLOAD_DIR, doc_id + ".png"), "wb") as fh:
        fh.write(data)
    db = get_db()
    db.execute(
        "INSERT INTO documents (id, filename, width, height) VALUES (?, ?, ?, ?)",
        (doc_id, secure_filename(f.filename) or "scan.png", width, height),
    )
    return redirect(url_for("editor", doc_id=doc_id))


@app.get("/doc/<doc_id>")
def editor(doc_id):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if doc is None:
        abort(404)
    return render_template("editor.html", doc_id=doc_id, filename=doc["filename"])


@app.get("/doc/<doc_id>/image")
def original_image(doc_id):
    path = os.path.join(UPLOAD_DIR, doc_id + ".png")
    if not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="image/png")


# ---------------- API ----------------

@app.get("/api/doc/<doc_id>/boxes")
def list_boxes(doc_id):
    db = get_db()
    db.execute("BEGIN")
    try:
        state = fetch_state(db, doc_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if state is None:
        return jsonify(error="not_found"), 404
    return jsonify(state)


@app.post("/api/doc/<doc_id>/boxes")
def add_box(doc_id):
    data = request.get_json(silent=True) or {}
    try:
        x = int(round(float(data["x"])))
        y = int(round(float(data["y"])))
        w = int(round(float(data["w"])))
        h = int(round(float(data["h"])))
    except (KeyError, TypeError, ValueError):
        return jsonify(error="bad_box", message="框坐标无效"), 400

    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        doc = db.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if doc is None:
            db.rollback()
            return jsonify(error="not_found"), 404
        # 夹取到图片范围内
        x = max(0, min(x, doc["width"] - 1))
        y = max(0, min(y, doc["height"] - 1))
        w = min(w, doc["width"] - x)
        h = min(h, doc["height"] - y)
        if w < 1 or h < 1:
            db.rollback()
            return jsonify(error="box_too_small", message="框太小"), 400
        db.execute(
            "INSERT INTO boxes (doc_id, x, y, w, h) VALUES (?, ?, ?, ?, ?)",
            (doc_id, x, y, w, h),
        )
        db.execute("UPDATE documents SET version = version + 1 WHERE id = ?", (doc_id,))
        state = fetch_state(db, doc_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return jsonify(state)


@app.delete("/api/doc/<doc_id>/boxes/<int:box_id>")
def delete_box(doc_id, box_id):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute(
            "DELETE FROM boxes WHERE id = ? AND doc_id = ?", (box_id, doc_id)
        )
        if cur.rowcount == 0:
            db.rollback()
            return jsonify(error="not_found"), 404
        db.execute("UPDATE documents SET version = version + 1 WHERE id = ?", (doc_id,))
        state = fetch_state(db, doc_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return jsonify(state)


@app.get("/api/doc/<doc_id>/preview")
def preview(doc_id):
    """按当前圈注渲染遮盖效果图，响应头携带所依据的圈注版本号。"""
    db = get_db()
    db.execute("BEGIN")
    try:
        state = fetch_state(db, doc_id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if state is None:
        return jsonify(error="not_found"), 404
    png = render_redacted(doc_id, state["boxes"])
    resp = send_file(io.BytesIO(png), mimetype="image/png")
    resp.headers["X-Annotations-Version"] = str(state["version"])
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/doc/<doc_id>/download")
def download(doc_id):
    """按核对过的圈注版本出图。版本不一致（其他窗口已保存改动）则 409 拒绝。"""
    data = request.get_json(silent=True) or {}
    raw = data.get("version", request.values.get("version"))
    try:
        expected = int(raw)
    except (TypeError, ValueError):
        return jsonify(error="version_required",
                       message="缺少核对版本号，请先生成预览"), 400

    db = get_db()
    # 版本校验与圈注快照在同一读事务内完成：受理即锁定所核对的圈注集合，
    # 之后渲染期间其他窗口的保存不影响本次出图。
    db.execute("BEGIN")
    try:
        state = fetch_state(db, doc_id)
        if state is None:
            db.rollback()
            return jsonify(error="not_found"), 404
        if state["version"] != expected:
            current = state["version"]
            db.rollback()
            return jsonify(error="stale_version",
                           message="圈注已被其他窗口修改，请刷新预览后重新核对",
                           current_version=current), 409
        snapshot_boxes = state["boxes"]
        filename = state["filename"]
        db.commit()
    except Exception:
        db.rollback()
        raise

    png = render_redacted(doc_id, snapshot_boxes)
    return send_file(
        io.BytesIO(png),
        mimetype="image/png",
        as_attachment=True,
        download_name="redacted_" + (filename or "scan.png"),
    )


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), threaded=True)
