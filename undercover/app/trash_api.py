"""The trash, on the server (core/trash.py; the maintainers' notes, Remote, the trash): what a delete asked from afar
left behind, and bringing it back.

    GET  /api/trash            what is in it: {items: [{id, kind, label, at, who, state, files, size}], size}
                               (the PC; the owner from afar)
    POST /api/trash/restore    {id}: put one thing back where it was (the PC; the owner from afar).
                               {all: true}: everything that is whole (PC only) -> {restored, failed}
    POST /api/trash/empty      {ids}: remove for good; no ids: everything that is whole (PC only, never from afar)

Nothing here empties by itself, and nothing empties from afar.
"""
from ..core import trash
from ..core.doctor import log as doctor_log
from ..core.voices import ModelError
from . import remote_api


def setup():
    """At startup: the kinds are known (their modules register), a take that was cut short is settled without
    deleting anything, and every trip to the trash is said on the PC."""
    from ..core import themes   # noqa: F401 - (each registers its kind in trash.KINDS)
    from ..doubleagent import project   # noqa: F401
    from ..frontman import history, songs   # noqa: F401
    from ..speakeasy import speak   # noqa: F401
    if _taken not in trash.HEARD:
        trash.HEARD.append(_taken)
    for item_id in trash.settle():
        doctor_log(f"The trash: a delete from afar that was cut short ({item_id}) was put back where it could be.")


def _taken(item: dict, who: dict | None):
    if who is not None:
        remote_api.announce({"label": who["label"], "name": who["device"]}, f"deleted {item['label']}: it is in the trash, Restore brings it back")


def state() -> dict:
    items = trash.items()
    return {"items": items, "size": sum(i["size"] for i in items)}


def handle(h, method: str, p: str) -> bool:
    if p != "/api/trash" and not p.startswith("/api/trash/"):
        return False
    afar = getattr(h, "afar", None)   # None: asked at the PC
    if p == "/api/trash" and method == "GET":
        h._json(state())
        return True
    if method != "POST" or p not in ("/api/trash/restore", "/api/trash/empty"):
        raise LookupError("Not found")
    b = h._body()
    if p == "/api/trash/empty":
        if afar is not None:
            raise ModelError("The trash is emptied at the PC.")
        ids = b.get("ids")
        got = trash.empty([i for i in ids if isinstance(i, str)] if isinstance(ids, list) else None)
        doctor_log(f"The trash: {len(got['removed'])} item{'s' if len(got['removed']) != 1 else ''} removed for good at the PC.")
        h._json({**state(), **got})
        return True
    if b.get("all"):
        if afar is not None:
            raise ModelError("Restore all is done at the PC. From afar, restore one thing at a time.")
        restored, failed = [], []
        for item in trash.items():
            if item["state"] == "unreadable":
                continue
            try:
                restored.append(trash.restore(item["id"])["label"])
            except (ModelError, LookupError, OSError) as e:
                failed.append({"label": item["label"], "why": str(e)})
        doctor_log(f"The trash: {len(restored)} restored at the PC, {len(failed)} couldn't be.")
        h._json({**state(), "restored": restored, "failed": failed})
        return True
    got = trash.restore(b.get("id") if isinstance(b.get("id"), str) else "")
    if afar is not None:
        remote_api.announce(afar, f"restored {got['label']} from the trash")
    else:
        doctor_log(f"The trash: {got['label']} restored at the PC.")
    h._json({**state(), "restored": [got["label"]]})
    return True
