import os
from secrets import compare_digest

from fastapi import HTTPException, Request


def authorize(request: Request):
    read = os.environ.get("HOTDAY_READ_TOKEN", "")
    write = os.environ.get("HOTDAY_WRITE_TOKEN", "")
    if not read or not write or read == write:
        raise HTTPException(503, "Internal credentials unavailable")
    token = request.headers.get("authorization", "").encode()
    if compare_digest(token, ("Bearer " + write).encode()):
        return
    if not compare_digest(token, ("Bearer " + read).encode()):
        raise HTTPException(401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    if request.method != "GET":
        raise HTTPException(403, "Refresh permission required")
