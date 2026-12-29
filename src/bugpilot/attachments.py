"""Screenshots shared by HTTP and MCP. Only committed rows make a file visible."""

import fcntl
import io
import os
import re
import secrets
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from fastapi import HTTPException, Request
from PIL import Image, ImageOps, UnidentifiedImageError

from . import db, security
from .operations import Context


def _image_has_transparency(image: Image.Image) -> bool:
    if image.mode in ("RGBA", "LA"):
        alpha = image.getchannel("A")
        return alpha.getextrema()[0] < 255
    if image.mode == "P" and "transparency" in image.info:
        rgba = image.convert("RGBA")
        return rgba.getchannel("A").getextrema()[0] < 255
    return False


def clean_image_bytes(raw: bytes) -> tuple[bytes, str]:
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise HTTPException(413, "每张截图须在 10 MiB 内")
    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > 24_000_000 or getattr(
                image, "is_animated", False
            ):
                raise HTTPException(422, "仅接受不超过 2400 万像素的静态截图")
            fmt = "JPEG" if image.format == "JPEG" else "PNG"
            oriented = ImageOps.exif_transpose(image)
            target_mode = (
                "RGB"
                if fmt == "JPEG" or not _image_has_transparency(oriented)
                else "RGBA"
            )
            clean = oriented.convert(target_mode)
            clean.info.clear()
            stream = io.BytesIO()
            if fmt == "JPEG":
                clean.save(stream, format="JPEG", quality=90)
            else:
                clean.save(stream, format="PNG", optimize=True)
            if stream.tell() > 10 * 1024 * 1024:
                raise HTTPException(413, "解码后截图过大，请压缩后重试")
            return stream.getvalue(), fmt.lower()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        ValueError,
        OSError,
        SyntaxError,
    ) as exc:
        raise HTTPException(422, "请上传有效的 PNG、JPEG 或 WebP 图片") from exc


def _check(ctx: Context, pid: str, number: int) -> str:
    bug = ctx.bug(pid, number)
    count = ctx.conn.execute(
        "SELECT count(*) FROM attachments WHERE project_id=? AND number=?",
        (pid, number),
    ).fetchone()[0]
    if count >= 8:
        raise HTTPException(409, "每条 Bug 最多附 8 张截图")
    return bug.status


@contextmanager
def upload(
    request: Request,
    pid: str,
    number: int,
    read: Callable[[], bytes],
    *,
    bearer: bool = False,
) -> Iterator[tuple[Context, int]]:
    """The caller may finalize the issue in the same transaction as the attachment."""

    def authorize(conn: sqlite3.Connection) -> tuple[Context, str]:
        user = security.authenticate_bearer(conn, request) if bearer else None
        ctx = Context(conn, request, user_row=user)
        return ctx, _check(ctx, pid, number)

    with db.connect() as conn:
        initial, status = authorize(conn)
    data, fmt = clean_image_bytes(read())
    name = f"{secrets.token_hex(20)}.{fmt}"
    path = db.home() / "attachments" / name
    pending = path.with_name(f".{name}.pending")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(pending, flags | getattr(os, "O_EXLOCK", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        info = os.fstat(fd)
        try:
            if not hasattr(os, "O_EXLOCK"):
                fcntl.flock(fd, fcntl.LOCK_EX)
            out.write(data)
            out.flush()
            os.fsync(fd)
            with db.connect(write=True) as conn:
                ctx, current = authorize(conn)
                if initial.user.id != ctx.user.id or current != status:
                    raise HTTPException(409, "登录身份或问题状态已变化，请重新上传")
                aid = conn.execute(
                    "INSERT INTO attachments(project_id,number,filename,media_type) VALUES(?,?,?,?)",
                    (pid, number, name, f"image/{fmt}"),
                ).lastrowid
                assert aid is not None
                ctx.event(pid, number, "attachment", "添加了截图", aid)
                yield ctx, aid
                # Link last, without overwriting. A crash leaves a recognizable locked
                # pair until startup can check the committed filename.
                if (
                    not os.path.samestat(pending.lstat(), info)
                    or os.fstat(fd).st_nlink != 1
                ):
                    raise HTTPException(409, "截图暂存文件已变化，请重新上传")
                db.on_rollback(conn, lambda: db.unlink_owned(path, info))
                os.link(pending, path, follow_symlinks=False)
        finally:
            db.unlink_owned(pending, info)


def recover() -> None:
    """Reconcile only our interrupted uploads. Skip writers in the other API process."""
    root = db.home() / "attachments"
    for pending in root.glob(".*.pending"):
        match = re.fullmatch(r"\.([0-9a-f]{40}\.(?:png|jpeg))\.pending", pending.name)
        if not match:
            continue
        try:
            if not stat.S_ISREG(pending.lstat().st_mode):
                continue
            fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb"):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if (
                    info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or info.st_nlink > 2
                ):
                    continue
                if not os.path.samestat(pending.lstat(), info):
                    continue
                name = match[1]
                with db.connect(write=True) as conn:
                    if not conn.execute(
                        "SELECT 1 FROM attachments WHERE filename=?", (name,)
                    ).fetchone():
                        db.unlink_owned(root / name, info)
                    db.unlink_owned(pending, info)
        except (FileNotFoundError, BlockingIOError):
            continue
